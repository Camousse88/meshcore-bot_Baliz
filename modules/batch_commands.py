"""Sequential remote CLI administration using the bot's existing radio identity."""

import asyncio
import re
import time
from collections.abc import Callable
from typing import Any

from meshcore import EventType
from meshcore.packets import TxtType

from .clock_reply import ClockReplyWatch
from .models import DM_BODY_LIMIT

OPERATION = 'repeater_batch_commands'
MAX_TARGETS = 100
MAX_COMMANDS = 30
FULL_KEY = re.compile(r'[0-9a-f]{64}')
ERROR_REPLY = re.compile(r'^(?:err\b|error\b|unknown (?:cmd|command)\b|invalid\b|usage\b|denied\b)', re.I)
SUCCESS = {'accepted', 'verified'}


def repeater_targets(conn) -> list[dict[str, str]]:
    rows = conn.execute(
        """SELECT lower(public_key), name FROM complete_contact_tracking
           WHERE lower(role) = 'repeater' AND length(public_key) = 64
           ORDER BY lower(name), public_key"""
    )
    return [{'key': key, 'name': name or key[:12]} for key, name in rows if FULL_KEY.fullmatch(key)]


def _cli_line(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Enter a non-empty CLI command.')
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError('Each command must be a single line without control characters.')
    if len(value.strip().encode('utf-8')) > DM_BODY_LIMIT:
        raise ValueError(f'Each command must fit in {DM_BODY_LIMIT} UTF-8 bytes.')
    return value.strip()


def make_plan(data: Any, options: list[dict[str, str]]) -> dict[str, Any]:
    """Validate the web input and freeze the targets and command order."""
    if not isinstance(data, dict):
        raise ValueError('Expected a batch plan.')
    selected = data.get('targets')
    pilot = data.get('pilot')
    available = {target['key']: target for target in options}
    if (not isinstance(selected, list) or not 1 <= len(selected) <= MAX_TARGETS
            or any(not isinstance(key, str) or key not in available for key in selected)):
        raise ValueError(f'Select between 1 and {MAX_TARGETS} known repeaters.')
    if len(set(selected)) != len(selected):
        raise ValueError('Select each repeater once.')
    if pilot is not None and pilot != '':
        if not isinstance(pilot, str) or pilot not in selected:
            raise ValueError('Select a pilot from the chosen repeaters.')
        selected = [pilot, *(key for key in selected if key != pilot)]
        phase = 'pilot'
    else:
        phase = 'batch'
    lines = data.get('commands')
    if not isinstance(lines, str) or len(lines) > MAX_COMMANDS * (DM_BODY_LIMIT + 2):
        raise ValueError('Enter the commands, one per line.')
    steps = [{'command': _cli_line(line)} for line in lines.replace('\r\n', '\n').split('\n') if line.strip()]
    if not 1 <= len(steps) <= MAX_COMMANDS:
        raise ValueError(f'Enter between 1 and {MAX_COMMANDS} commands.')
    checks = data.get('checks', [])
    if not isinstance(checks, list) or len(checks) > len(steps):
        raise ValueError('Invalid readback checks.')
    for check in checks:
        if not isinstance(check, dict):
            raise ValueError('Invalid readback check.')
        step = check.get('line')
        expected = check.get('expected')
        if (type(step) is not int or not 1 <= step <= len(steps)
                or not isinstance(expected, str) or not expected.strip()
                or len(expected.encode('utf-8')) > DM_BODY_LIMIT
                or len(expected.splitlines()) != 1):
            raise ValueError('Each readback needs a command number and an exact expected line.')
        if 'readback' in steps[step - 1]:
            raise ValueError('Use one readback per command.')
        steps[step - 1].update(readback=_cli_line(check.get('command')), expected=expected.strip())
    return {'targets': [available[key] for key in selected], 'steps': steps, 'phase': phase}


def _radio_ready(bot) -> bool:
    return bool(bot.connected and bot.meshcore and not bot.is_radio_offline and not bot.is_radio_zombie)


async def _send_cli(bot, contact, command, seen) -> tuple[str, str]:
    # Repeater firmware uses second-resolution timestamps to deduplicate commands.
    await asyncio.sleep(1.1)
    await bot.bot_tx_rate_limiter.wait_for_tx()
    if not _radio_ready(bot):
        return 'not_sent', 'Radio unavailable.'

    def is_new_cli_reply(payload):
        if payload.get('txt_type') != TxtType.CLI_DATA.value:
            return False
        fingerprint = (payload.get('sender_timestamp'), payload.get('text'))
        if fingerprint in seen:
            return False
        seen.add(fingerprint)
        return True

    with ClockReplyWatch(bot, contact['public_key'], accept=is_new_cli_reply) as watch:
        if watch.subscription is None:
            return 'not_sent', 'CLI reply capture unavailable.'
        try:
            result = await asyncio.wait_for(
                bot.meshcore.commands.send_cmd(contact, command, dst_type=2), timeout=15
            )
        except (OSError, TimeoutError):
            return 'no_reply', 'Transmission could not be confirmed.'
        if getattr(result, 'type', None) != EventType.MSG_SENT:
            if (getattr(result, 'type', None) == EventType.ERROR
                    and getattr(result, 'payload', {}).get('reason') != 'no_event_received'):
                return 'not_sent', 'The companion rejected the transmission.'
            return 'no_reply', 'Transmission could not be confirmed.'
        suggested_ms = result.payload.get('suggested_timeout', 0)
        timeout = max(25, min(75, suggested_ms / 1000 * 2 + 8))
        received, reply = await watch.wait(timeout)
    if not received:
        return 'no_reply', ''
    return ('rejected' if ERROR_REPLY.match(reply) else 'accepted'), reply


async def _admin_access(bot, contact) -> bool:
    """The empty login asks the repeater to confirm Baliz's existing ACL entry."""
    await bot.bot_tx_rate_limiter.wait_for_tx()
    if not _radio_ready(bot):
        return False
    try:
        login = await asyncio.wait_for(
            bot.meshcore.commands.send_login_sync(contact['public_key'], '', timeout=30), timeout=45
        )
    except (OSError, TimeoutError):
        return False
    if getattr(login, 'type', None) != EventType.LOGIN_SUCCESS:
        return False
    payload = login.payload
    return (payload.get('is_admin') is True
            and str(payload.get('pubkey_prefix', '')).lower() == contact['public_key'][:12])


async def run_batch(
    bot, plan, publish: Callable[[dict[str, Any]], None], remote_cli_lock,
    *, clock_reply_deadline: Callable[[str], float],
) -> dict[str, Any]:
    """Persist each result as it arrives and stop at the first unresolved step."""
    phase = plan['phase']
    targets = plan['targets'][:1] if phase == 'pilot' else plan['targets']
    result: dict[str, Any] = {'phase': phase, 'state': 'running', 'rows': []}

    def log(target, line, status, **details):
        result['rows'].append({'target': target['name'], 'target_key': target['key'], 'line': line, 'status': status, **details})
        publish(result)

    def paused(index):
        result.update(state='paused', next_index=index + 1)
        publish(result)
        return result

    resolver = bot.command_manager.dm_contacts
    for index, target in enumerate(targets):
        key = target['key']
        log(target, 0, 'checking_access')
        if not _radio_ready(bot):
            log(target, 0, 'not_sent', reply='Radio unavailable.')
            return paused(index)
        async with remote_cli_lock, resolver.use(key) as resolved:
            contact = resolved.contact
            if not contact or contact.get('type') != 2 or str(contact.get('public_key', '')).lower() != key:
                log(target, 0, 'not_sent', reply='Repeater contact unavailable.')
                return paused(index)
            if resolver.identify(key[:12])[0] != key:
                log(target, 0, 'not_sent', reply='The repeater’s radio address is ambiguous.')
                return paused(index)
            # Clock sync can also elicit a CLI reply. Let its response window
            # expire before sending commands to the same repeater.
            wait = clock_reply_deadline(key) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            if not await _admin_access(bot, contact):
                log(target, 0, 'access_unconfirmed', reply='Administrator access was not confirmed by the repeater.')
                return paused(index)

            log(target, 0, 'access_confirmed')
            seen: set[tuple[int, str]] = set()
            for line, step in enumerate(plan['steps'], start=1):
                command = step['command']
                log(target, line, 'sending', command=command)
                status, reply = await _send_cli(bot, contact, command, seen)
                details = {'command': command, 'reply': reply}
                if 'readback' in step and status in {'accepted', 'no_reply'}:
                    details.update(readback=step['readback'], expected=step['expected'])
                    log(target, line, 'checking', **details)
                    check_status, check_reply = await _send_cli(bot, contact, step['readback'], seen)
                    details.update(check_reply=check_reply)
                    if check_status == 'accepted':
                        lines = [part.strip() for part in check_reply.splitlines()]
                        status = 'verified' if step['expected'] in lines else 'mismatch'
                    else:
                        status = f'check_{check_status}'
                log(target, line, status, **details)
                if status not in SUCCESS:
                    return paused(index)

    result['state'] = 'pilot_passed' if phase == 'pilot' and len(plan['targets']) > 1 else 'finished'
    return result
