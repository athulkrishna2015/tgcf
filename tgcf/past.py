"""The module for running tgcf in past mode.

- past mode can only operate with a user account.
- past mode deals with all existing messages.
"""

import asyncio
import logging
import os
import time

from telethon import TelegramClient
from telethon.errors import TimeoutError as TelethonTimeoutError
from telethon.errors.rpcerrorlist import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatForwardsRestrictedError,
    ChatWriteForbiddenError,
    FloodPremiumWaitError,
    FloodWaitError,
    ServerError,
    UsernameNotOccupiedError,
    UserNotParticipantError,
    WorkerBusyTooLongRetryError,
)
from telethon.tl.custom.message import Message
from telethon.tl.patched import MessageService

from rich.progress import Progress, TextColumn, SpinnerColumn, TimeElapsedColumn
from tgcf import config
from tgcf import storage as st
from tgcf.config import CONFIG, get_SESSION, write_config
from tgcf.dedupe_index import get_index, message_hashes
from tgcf.plugins import apply_plugins
from tgcf.utils import clean_session_files, send_message, is_batching_safe, get_proxy_config, update_proxies_from_channel


NETWORK_RETRY_DELAY = 30  # seconds to wait before retrying after a network error

# Telegram raises these when its workers are saturated (e.g.
# WorkerBusyTooLongRetryError: "Telegram workers are too busy to respond
# immediately"). They are transient and carry NO wait time - the only correct
# response is a short backoff and a retry on the same account. Previously they
# fell through to the generic handler, which aborted the whole channel for the
# run, so a brief server hiccup silently stranded every pending message.
TRANSIENT_ERRORS = (
    WorkerBusyTooLongRetryError,
    ServerError,
)

# Both carry a `.seconds` wait. FloodPremiumWaitError is raised on premium
# accounts for the same reason as FloodWaitError and must be handled the same
# way, or it too falls through to the fatal path.
FLOOD_ERRORS = (
    FloodWaitError,
    FloodPremiumWaitError,
)

TRANSIENT_BACKOFF = 10  # seconds to wait before retrying a saturated request
MAX_TRANSIENT_RETRIES = 12  # ~2 minutes of backoff before giving up on one message

# Telegram supports at most ~10M messages per channel. Once a
# destination archive's message IDs pass that limit, its oldest
# posts can drop out of reachable history and be lost. Only
# destinations are checked: they are ours to rotate (start a new
# archive channel) when approaching the limit, whereas source
# channels are not under our control and warning on them would be
# unactionable noise. Warn once per destination per run when a
# forwarded destination message ID crosses the limit. Current
# destination IDs are far below it; this is a guardrail.
MESSAGE_ID_WARN_THRESHOLD = 10_000_000


def _warn_if_over_message_limit(channel_id, label, message_id) -> bool:
    """Warn if a forwarded destination message ID exceeds Telegram's
    ~10M-per-channel limit.

    Only destinations are checked: they are ours to rotate (start a
    new archive channel) when approaching the limit, whereas source
    channels are not under our control and a warning there would be
    unactionable noise. Returns True when a warning was emitted."""
    if not message_id or message_id <= MESSAGE_ID_WARN_THRESHOLD:
        return False
    if label and str(label) != str(channel_id):
        label_part = f"{label} (id={channel_id})"
    else:
        label_part = f"id={channel_id}"
    logging.warning(
        f"destination channel {label_part} message ID {message_id} "
        f"exceeds {MESSAGE_ID_WARN_THRESHOLD:,}: Telegram supports only "
        "about 10M messages per channel, so the oldest messages in "
        "this destination may be lost / no longer accessible. Rotate "
        "to a new destination channel before more history is lost."
    )
    return True

# A dropped connection is transient too, but it needs different handling: the
# client must be reconnected before it will accept requests again. Telethon
# raises the *builtin* ConnectionError("Cannot send requests while
# disconnected") - there is no telethon-namespaced equivalent - so previously
# this fell through to the generic handler and every remaining channel was
# marked failed by one network blip.
CONNECTION_ERRORS = (
    ConnectionError,  # builtin; covers socket/network failures via OSError
    TelethonTimeoutError,
    asyncio.TimeoutError,
    # Telethon raises this (an EOFError subclass) when the server closes the
    # connection mid-request: "0 bytes read on a total of 8 expected bytes".
    EOFError,
    asyncio.IncompleteReadError,
)


def _task_was_cancelled() -> bool:
    """True if the current task is genuinely being cancelled.

    Telethon cancels the futures behind in-flight RPCs when it disconnects
    (e.g. its update loop dies and calls disconnect()). Awaiting such a
    future raises asyncio.CancelledError in *this* task even though nobody
    cancelled this task. A real cancellation (Ctrl-C, runner shutdown) must
    still propagate; a spurious one is just a dropped connection and should
    go through the reconnect-and-retry path. The tell is task.cancelling().

    asyncio.CancelledError inherits BaseException, so no `except Exception`
    anywhere catches it - without explicit handling it escapes every retry
    handler in this module and kills the whole run.
    """
    task = asyncio.current_task()
    cancelling = getattr(task, "cancelling", None)
    return bool(cancelling and cancelling() > 0)


def _stop_update_loop(client) -> None:
    """Cancel Telethon's update loop on a past-mode client.

    connect() spawns _update_loop unconditionally, even with
    receive_updates=False. Past mode never needs updates, and that loop's
    fatal-error path disconnects the client mid-request, cancelling
    in-flight RPCs (see _task_was_cancelled). Cancelling the handle keeps
    it off after both the initial start and manual reconnects. The loop
    swallows CancelledError itself, so this exits cleanly.
    """
    handle = getattr(client, "_updates_handle", None)
    if handle is not None and not handle.done():
        handle.cancel()


async def reconnect(client) -> bool:
    """Force-reconnect a disconnected client. True if it came back.

    Telethon's auto-reconnect can be disabled or wedged after an unclean drop,
    so disconnect first and reconnect explicitly rather than trusting
    client.connect() to no-op.
    """
    try:
        if client.is_connected():
            await client.disconnect()
    except Exception as err:  # noqa: BLE001 - best effort teardown
        logging.debug(f"pre-reconnect disconnect raised: {err}")
    for attempt in range(3):
        try:
            await asyncio.wait_for(client.connect(), timeout=30)
            _stop_update_loop(client)
            return True
        except asyncio.CancelledError as err:
            if _task_was_cancelled():
                raise
            logging.warning(f"reconnect attempt {attempt + 1}/3 cancelled by disconnect: {err}")
            return False
        except Exception as err:  # noqa: BLE001
            logging.warning(
                f"reconnect attempt {attempt + 1}/3 failed: "
                f"{type(err).__name__}: {err}"
            )
            await asyncio.sleep(5 * (attempt + 1))
    return False

# Errors meaning "we cannot reach this channel" rather than "something went
# wrong while forwarding". The former is a standing condition only the operator
# can fix (re-join the channel, fix the id); it is reported but must NOT fail
# the run, or a permanently-dead source would keep the build red forever.
#
# ValueError is in this set because Telethon raises it from entity resolution
# ("Could not find the input entity for PeerChannel(...)") rather than an RPC
# error type - it is what an unreachable channel actually looks like.
async def probe_access(client, src, dest, label, attempts=3):
    """Check an account can reach src and every destination. None means yes.

    A dropped connection is NOT evidence that the account lacks access. Treating
    it as such recorded the account in access_cache for the rest of the run, so a
    single Errno 104 could knock out the only account able to read a channel and
    fail it for that cycle. Retry after reconnecting; only report a genuine
    access failure if the retries still fail.
    """
    last = None
    for attempt in range(attempts):
        try:
            await client.get_entity(src)
            for d in dest:
                await client.get_entity(d)
            return None
        except (CONNECTION_ERRORS + (asyncio.CancelledError,)) as err:
            if isinstance(err, asyncio.CancelledError) and _task_was_cancelled():
                raise
            last = err
            logging.warning(
                f"  {label} disconnected while probing ({type(err).__name__}); "
                f"reconnecting ({attempt + 1}/{attempts})"
            )
            if not await reconnect(client):
                break
        except Exception as err:  # noqa: BLE001 - genuine access failure
            return err
    return last


ACCESS_ERRORS = (
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    UsernameNotOccupiedError,
    UserNotParticipantError,
)

# Telethon raises a bare ValueError from entity resolution ("Could not find the
# input entity for PeerChannel(...)") rather than an RPC error type, so the
# exception type alone cannot identify it. Matching on the message instead of
# treating every ValueError as "inaccessible" - that would mask real bugs.
_ENTITY_ERROR_MARKERS = ("could not find the input entity", "access to entity")


def is_access_error(err: Exception) -> bool:
    """True if err means the channel is unreachable, not that forwarding broke."""
    if isinstance(err, ACCESS_ERRORS):
        return True
    if isinstance(err, ValueError):
        message = str(err).lower()
        return any(marker in message for marker in _ENTITY_ERROR_MARKERS)
    return False


async def forward_job(resilient: bool = False, clear_cache: bool = False) -> None:
    """Forward all existing messages in the concerned chats.

    Args:
        resilient: If True, Telethon will retry connecting forever on network errors
                   instead of giving up after 5 attempts. Progress is preserved via
                   saved offsets, so it always resumes from the last forwarded message.
        clear_cache: If True, deletes the access cache file before starting.
    """
    clean_session_files()
    if clear_cache:
        if os.path.exists(config.ACCESS_CACHE_FILE):
            os.remove(config.ACCESS_CACHE_FILE)
            logging.info("Access cache cleared.")

    if CONFIG.login.user_type != 1:
        logging.warning(
            "You cannot use bot account for tgcf past mode. Telegram does not allow bots to access chat history."
        )
        return
    SESSION = get_SESSION()
    failed = await _run_forward_job(
        SESSION, resilient=resilient, clear_cache=clear_cache
    )
    if failed:
        # Exit non-zero so a failed cycle shows up as a red build instead of
        # looking identical to a run that simply had nothing to do.
        raise SystemExit(
            f"{len(failed)} channel(s) failed while forwarding: {', '.join(failed)}"
        )


async def _run_forward_job(SESSION, resilient: bool = False, clear_cache: bool = False) -> None:
    """Core forwarding logic — runs one full pass through all channels."""
    from telethon.sessions import StringSession
    # connection_retries=-1 means Telethon retries forever (used in resilient mode)
    actual_retries = -1 if resilient else 5
    if resilient:
        logging.info(
            "Resilient mode ON: will retry connecting indefinitely if network drops."
        )
        
    clients = []
    flood_until = []
    client_names = []
    client_user_ids = []
    primary_client = None

    max_retries = 10
    for attempt in range(max_retries):
        clients = []
        flood_until = []
        
        proxy_config = get_proxy_config()
        primary_client = TelegramClient(
            SESSION, CONFIG.login.API_ID, CONFIG.login.API_HASH,
            connection_retries=2,
            retry_delay=2,
            auto_reconnect=False,
            # Past mode only reads history via iter_messages; it never needs
            # real-time updates. Leaving the update loop on triggers Telethon's
            # channel-diff machinery (apply_channel_difference / end_get_diff),
            # which races on a dropped connection and raises RuntimeError
            # ('Called end_get_diff on an entry which was not getting diff for'),
            # taking down the whole run even though forwarding would otherwise
            # recover.
            receive_updates=False,
            **proxy_config
        )
        clients.append(primary_client)
        flood_until.append(0.0)
        
        for idx, alt_session in enumerate(CONFIG.login.ALT_SESSION_STRINGS):
            if alt_session.strip():
                alt_client = TelegramClient(
                    StringSession(alt_session.strip()), CONFIG.login.API_ID, CONFIG.login.API_HASH,
                    connection_retries=2,
                    retry_delay=2,
                    auto_reconnect=False,
                    receive_updates=False,
                    **proxy_config
                )
                clients.append(alt_client)
                flood_until.append(0.0)
                logging.info(f"Loaded alternate session {idx + 1}")

        client_names = [None] * len(clients)
        client_user_ids = [None] * len(clients)

        async def start_client(i, client):
            await client.start()
            me = await client.get_me()
            client_user_ids[i] = me.id
            name = getattr(me, "first_name", "")
            if getattr(me, "last_name", ""):
                name += f" {me.last_name}"
            if getattr(me, "username", ""):
                name += f" (@{me.username})"
            if not name:
                name = getattr(me, "phone", f"Account {i}")
            client_names[i] = name

            if i > 0:
                logging.info(f"Alternate account {i} ({name}) connected successfully.")
            else:
                logging.info(f"Primary account ({name}) connected successfully.")

        try:
            try:
                await asyncio.gather(*(start_client(i, client) for i, client in enumerate(clients)))
            except asyncio.CancelledError:
                if _task_was_cancelled():
                    raise
                raise ConnectionError("startup cancelled by a Telethon disconnect") from None
            # Set the actual connection retries for the rest of the execution
            for c in clients:
                c._connection_retries = actual_retries
                c._retry_delay = 30
                c._auto_reconnect = True
                _stop_update_loop(c)
            asyncio.create_task(update_proxies_from_channel(primary_client))
            break  # Success!
        except Exception as e:
            logging.warning(f"Connection attempt {attempt + 1} failed: {e}")
            from tgcf.utils import invalidate_proxy
            invalidate_proxy()
            for c in clients:
                try:
                    await c.disconnect()
                except Exception:
                    pass
            if attempt == max_retries - 1:
                logging.error("Failed to connect after all proxy retries.")
                raise e
            logging.info("Retrying with a different proxy...")

    config.from_to = await config.load_from_to(primary_client, config.CONFIG.forwards)
    client = primary_client
    unavailable_channels = []
    skipped_channels = []
    finished_channels = []
    warned_dest_over_limit = set()  # destination ids already warned about this run
    # Minimal upfront info for sorting (Names and TTL for Primary Account only)
    logging.info("Fetching minimal channel info for sorting...")
    access_cache = config.read_access_cache()
    channel_data_list = []

    async def get_basic_info(from_to, forward):
        src, dest = from_to
        has_ttl = False
        try:
            src_entity = await primary_client.get_entity(src)
            has_ttl = bool(getattr(src_entity, "ttl_period", 0))
        except Exception:
            pass
        return {
            "src": src,
            "dest": dest,
            "forward": forward,
            "real_name": forward.source_name,
            "con_name": forward.con_name if forward.con_name else "Unnamed",
            "has_ttl": has_ttl,
        }

    active_forwards = [f for f in config.CONFIG.forwards if f.use_this]
    results = await asyncio.gather(
        *(
            get_basic_info(ft, f)
            for ft, f in zip(config.from_to.items(), active_forwards)
        )
    )
    channel_data_list = list(results)

    # Sort channels by presence of delete timer (TTL) first
    channel_data_list.sort(key=lambda x: not x["has_ttl"])

    try:
        with Progress(
            SpinnerColumn(),
            TextColumn("[bold blue]{task.fields[channel]}[/bold blue]"),
            TextColumn("[progress.description]{task.description}"),
            TimeElapsedColumn(),
        ) as progress:
            for data in channel_data_list:
                src = data["src"]
                dest = data["dest"]
                forward = data["forward"]
                real_name = data["real_name"]
                con_name = data["con_name"]

                # Lazy Client Selection
                client = None
                active_client_idx = -1
                allowed_clients = []

                for i in range(len(clients)):
                    uid = client_user_ids[i]
                    if str(src) in access_cache and uid in access_cache[str(src)]:
                        continue

                    label = f"Account {i} ({client_names[i]})"
                    err = await probe_access(clients[i], src, dest, f"{label} for {real_name}")
                    if err is None:
                        # Found a working client!
                        allowed_clients.append(i)
                        client = clients[i]
                        active_client_idx = i
                        # STOP SEARCHING: If the primary (or first available) account
                        # works, we are done.
                        break

                    # Genuine access failure: remember it so later channels don't
                    # re-probe this account needlessly.
                    if str(src) not in access_cache:
                        access_cache[str(src)] = []
                    if uid not in access_cache[str(src)]:
                        access_cache[str(src)].append(uid)
                    logging.warning(f"  {label} cannot access {real_name}: {err}")

                if not allowed_clients:
                    # Standing condition, not a regression: one unreachable source
                    # must not fail the whole run and hold back the other 22
                    # channels. Reported, but non-fatal.
                    name = con_name if con_name else str(src)
                    logging.error(
                        f"Skipping inaccessible connection {name} (source={src}): "
                        "no account has access."
                    )
                    skipped_channels.append(f"{src} ({name})")
                    progress.update(task_id, description="[bold yellow]Skipped[/bold yellow]", visible=False)
                    continue

                if active_client_idx == -1:
                    # All allowed clients are in FloodWait
                    active_client_idx = allowed_clients[0]
                    client = clients[active_client_idx]

                last_id = 0
                # Highest message id we have looked at. Tracked separately from
                # last_id (last *forwarded*) because messages dropped by the
                # filter plugin are handled correctly by being skipped - but the
                # watermark still has to move past them, or every run re-fetches
                # the same filtered messages forever.
                seen_id = forward.offset or 0
                # Set if a batch was abandoned after exhausting retries. In that
                # case messages are genuinely unforwarded, so the watermark must
                # NOT be advanced past them.
                abandoned = False
                abandon_reason = None
                stripped_id = str(src).replace("-100", "")
                task_id = progress.add_task(
                    "Connecting...",
                    channel=f"{real_name[:20]:<20}",
                )
                
                try:

                    batch_safe = is_batching_safe(forward.plugins)
                    batch = []
                    
                    async def flush_batch():
                        nonlocal batch, last_id, abandoned
                        if not batch: return
                        transient_tries = 0

                        while True:
                            try:
                                now = time.time()
                                available_idx = -1
                                for i in allowed_clients:
                                    if now >= flood_until[i]:
                                        available_idx = i
                                        break
                                        
                                if available_idx == -1:
                                    # Sleep asynchronously. time.sleep() here
                                    # blocks the event loop for the whole flood
                                    # wait (observed: 3383s), starving
                                    # Telethon's send/receive loops until the
                                    # server drops the stale connection.
                                    while True:
                                        remaining = min(flood_until[i] for i in allowed_clients) - time.time()
                                        if remaining <= 0:
                                            break
                                        progress.update(task_id, description=f"[bold yellow]FloodWait: all accounts banned. Resuming in {int(remaining)}s[/bold yellow]")
                                        await asyncio.sleep(min(remaining, 60))
                                    continue
                                    
                                active_client_idx = available_idx
                                active_client = clients[active_client_idx]
                                
                                index = get_index()
                                for d in dest:
                                    # Pre-forward duplicate check: skip media
                                    # already known in this destination, and
                                    # repeats within the batch itself. Skipped
                                    # messages still count as processed, so the
                                    # offset advances past them.
                                    to_send = []
                                    batch_hashes = set()
                                    for m in batch:
                                        hashes = message_hashes(m)
                                        if index.seen(d, m) or batch_hashes.intersection(hashes):
                                            index.skipped += 1
                                            continue
                                        to_send.append(m)
                                        batch_hashes.update(hashes)
                                    if not to_send:
                                        continue
                                    fwded_msgs = await active_client.forward_messages(
                                        d,
                                        [m.id for m in to_send],
                                        src,
                                        drop_author=not CONFIG.show_forwarded_from
                                    )
                                    for m in to_send:
                                        index.add(d, m)

                                    # Update st.stored for sent messages
                                    for i, m in enumerate(to_send):
                                        event = st.DummyEvent(m.chat_id, m.id)
                                        event_uid = st.EventUid(event)
                                        if event_uid not in st.stored:
                                            st.stored[event_uid] = {}
                                        if fwded_msgs and i < len(fwded_msgs) and fwded_msgs[i]:
                                            st.stored[event_uid].update({d: fwded_msgs[i].id})
                                            if d not in warned_dest_over_limit and _warn_if_over_message_limit(
                                                d, str(d), fwded_msgs[i].id
                                            ):
                                                warned_dest_over_limit.add(d)
                                            
                                last_id = batch[-1].id
                                msg_link = f"https://t.me/c/{stripped_id}/{last_id}"
                                account_name = client_names[active_client_idx]
                                progress.update(
                                    task_id, 
                                    description=f"Batch: [cyan]{last_id}[/cyan] ({len(batch)} msgs) [dim]({account_name})[/dim] - [blue]{msg_link}[/blue]"
                                )
                                
                                forward.offset = last_id
                                write_config(CONFIG, persist=False)
                                await asyncio.sleep(CONFIG.past.delay)
                                batch.clear()
                                break
                            except ChatForwardsRestrictedError:
                                logging.warning(f"Skipping batch ending in {batch[-1].id}: chat is protected.")
                                last_id = batch[-1].id
                                forward.offset = last_id
                                write_config(CONFIG, persist=False)
                                batch.clear()
                                break
                            except FLOOD_ERRORS as fwe:
                                logging.warning(f"Account {active_client_idx} hit FloodWait: sleeping for {fwe.seconds}s before retrying")
                                flood_until[active_client_idx] = time.time() + fwe.seconds
                            except TRANSIENT_ERRORS as err:
                                transient_tries += 1
                                if transient_tries > MAX_TRANSIENT_RETRIES:
                                    logging.error(
                                        f"Giving up on batch ending in {batch[-1].id} after "
                                        f"{transient_tries} transient errors: {err}"
                                    )
                                    abandoned = True
                                    batch.clear()
                                    break
                                logging.warning(
                                    f"Transient {type(err).__name__} on batch; retrying in "
                                    f"{TRANSIENT_BACKOFF}s ({transient_tries}/{MAX_TRANSIENT_RETRIES})"
                                )
                                await asyncio.sleep(TRANSIENT_BACKOFF)
                                continue
                            except (CONNECTION_ERRORS + (asyncio.CancelledError,)) as err:
                                if isinstance(err, asyncio.CancelledError) and _task_was_cancelled():
                                    raise
                                transient_tries += 1
                                idx = active_client_idx
                                if transient_tries > MAX_TRANSIENT_RETRIES:
                                    logging.error(
                                        f"Giving up on batch ending in {batch[-1].id} after "
                                        f"{transient_tries} connection errors: {err}"
                                    )
                                    abandoned = True
                                    abandon_reason = f"connection errors: {type(err).__name__}"
                                    batch.clear()
                                    break
                                logging.warning(
                                    f"Account {idx} disconnected ({type(err).__name__}); "
                                    f"reconnecting ({transient_tries}/{MAX_TRANSIENT_RETRIES})"
                                )
                                recovered = await reconnect(clients[idx])
                                # Park the account either way, so the availability
                                # loop prefers a healthy one while we retry.
                                flood_until[idx] = time.time() + (30 if recovered else 180)
                                if recovered:
                                    await asyncio.sleep(TRANSIENT_BACKOFF)
                                else:
                                    logging.warning(
                                        f"Account {idx} could not reconnect; "
                                        "deferring to other accounts"
                                    )
                                continue
                            except Exception as err:
                                logging.warning(f"Batch forward failed, falling back to one-by-one. Error: {err}")
                                # Fallback one by one. Each message is guarded so a single
                                # bad message cannot abort the remainder of the channel.
                                pending = list(batch)
                                batch.clear()
                                for m in pending:
                                    try:
                                        await process_one(m)
                                    except Exception as one_err:
                                        logging.error(f"Skipping message {m.id}: {one_err}")
                                break
                                
                    async def process_one(message):
                        nonlocal last_id, abandoned, abandon_reason
                        event = st.DummyEvent(message.chat_id, message.id)
                        event_uid = st.EventUid(event)

                        r_event_uid = None
                        tries = 0
                        while True:
                            try:
                                # 1. Determine active client from ALLOWED clients
                                now = time.time()
                                available_idx = -1
                                for i in allowed_clients:
                                    if now >= flood_until[i]:
                                        available_idx = i
                                        break
                                        
                                if available_idx == -1:
                                    # All ALLOWED clients are flooded. Sleep
                                    # until the earliest one expires, without
                                    # blocking the event loop (see above).
                                    while True:
                                        remaining = min(flood_until[i] for i in allowed_clients) - time.time()
                                        if remaining <= 0:
                                            break
                                        progress.update(task_id, description=f"[bold yellow]FloodWait: all accounts banned. Resuming in {int(remaining)}s[/bold yellow]")
                                        await asyncio.sleep(min(remaining, 60))
                                    continue
                                    
                                active_client_idx = available_idx
                                active_client = clients[active_client_idx]
                                
                                # 2. Get message object for active client
                                if active_client_idx == 0:
                                    active_message = message
                                else:
                                    active_message_list = await active_client.get_messages(src, ids=[message.id])
                                    if not active_message_list or not active_message_list[0]:
                                        progress.update(task_id, description=f"[bold red]Account {active_client_idx} failed to fetch {message.id}[/bold red]")
                                        flood_until[active_client_idx] = now + 300
                                        continue
                                    active_message = active_message_list[0]
                                    
                                # 3. Apply plugins
                                tm = await apply_plugins(active_message)
                                if not tm:
                                    break
                                st.stored[event_uid] = {}

                                if message.is_reply:
                                    r_event = st.DummyEvent(
                                        message.chat_id, message.reply_to_msg_id
                                    )
                                    r_event_uid = st.EventUid(r_event)
                                index = get_index()
                                for d in dest:
                                    if index.seen(d, message):
                                        index.skipped += 1
                                        continue
                                    if message.is_reply and r_event_uid in st.stored:
                                        tm.reply_to = st.stored.get(r_event_uid).get(d)
                                    fwded_msg = await send_message(d, tm)
                                    # Index both identities: a caption plugin
                                    # may make the sent copy's fallback hash
                                    # differ from the source message's.
                                    index.add(d, message)
                                    index.add(d, fwded_msg)
                                    st.stored[event_uid].update({d: fwded_msg.id})
                                    if d not in warned_dest_over_limit and _warn_if_over_message_limit(
                                        d, str(d), fwded_msg.id
                                    ):
                                        warned_dest_over_limit.add(d)
                                tm.clear()
                                last_id = message.id
                                
                                msg_link = f"https://t.me/c/{stripped_id}/{last_id}"
                                account_name = client_names[active_client_idx]
                                progress.update(
                                    task_id, 
                                    description=f"Msg: [cyan]{last_id}[/cyan] [dim]({account_name})[/dim] - [blue]{msg_link}[/blue]"
                                )
                                
                                forward.offset = last_id
                                write_config(CONFIG, persist=False)
                                await asyncio.sleep(CONFIG.past.delay)
                                break  # success

                            except ChatForwardsRestrictedError:
                                logging.warning(
                                    f"Skipping message {message.id} in {src}: chat is protected."
                                )
                                last_id = message.id
                                forward.offset = last_id
                                write_config(CONFIG, persist=False)
                                break  # skip this message

                            except FLOOD_ERRORS as fwe:
                                msg_link = f"https://t.me/c/{stripped_id}/{message.id}"
                                logging.warning(
                                    f"Account {active_client_idx} hit FloodWait: sleeping for {fwe.seconds}s before retrying — {msg_link}"
                                )
                                flood_until[active_client_idx] = time.time() + fwe.seconds
                                # Loop continues to retry with the next available account

                            except TRANSIENT_ERRORS as err:
                                tries += 1
                                if tries > MAX_TRANSIENT_RETRIES:
                                    logging.error(
                                        f"Giving up on message {message.id} after {tries} "
                                        f"transient errors: {err}"
                                    )
                                    # Offset is deliberately not advanced: the message
                                    # stays pending and the next run retries it.
                                    break
                                msg_link = f"https://t.me/c/{stripped_id}/{message.id}"
                                logging.warning(
                                    f"Transient {type(err).__name__} on {msg_link}; retrying in "
                                    f"{TRANSIENT_BACKOFF}s ({tries}/{MAX_TRANSIENT_RETRIES})"
                                )
                                await asyncio.sleep(TRANSIENT_BACKOFF)
                                continue

                            except (CONNECTION_ERRORS + (asyncio.CancelledError,)) as err:
                                if isinstance(err, asyncio.CancelledError) and _task_was_cancelled():
                                    raise
                                tries += 1
                                idx = active_client_idx
                                if tries > MAX_TRANSIENT_RETRIES:
                                    logging.error(
                                        f"Giving up on message {message.id} after {tries} "
                                        f"connection errors: {err}"
                                    )
                                    abandoned = True
                                    abandon_reason = f"connection errors: {type(err).__name__}"
                                    break
                                msg_link = f"https://t.me/c/{stripped_id}/{message.id}"
                                logging.warning(
                                    f"Account {idx} disconnected ({type(err).__name__}) on "
                                    f"{msg_link}; reconnecting ({tries}/{MAX_TRANSIENT_RETRIES})"
                                )
                                recovered = await reconnect(clients[idx])
                                flood_until[idx] = time.time() + (30 if recovered else 180)
                                if recovered:
                                    await asyncio.sleep(TRANSIENT_BACKOFF)
                                else:
                                    logging.warning(
                                        f"Account {idx} could not reconnect; "
                                        "deferring to other accounts"
                                    )
                                continue

                            except Exception as err:
                                logging.exception(err)
                                raise err

                    async for message in client.iter_messages(
                        src, reverse=True, offset_id=forward.offset
                    ):
                        message: Message

                        if forward.end and last_id > forward.end:
                            continue
                        if isinstance(message, MessageService):
                            continue

                        seen_id = message.id

                        if batch_safe:
                            tm = await apply_plugins(message)
                            if not tm:
                                continue
                            batch.append(message)
                            if len(batch) >= CONFIG.past.batch_size:
                                await flush_batch()
                        else:
                            await process_one(message)
                            
                    if batch_safe and batch:
                        await flush_batch()

                    # A channel that gave up mid-flight did NOT finish: report it
                    # as failed so the run exits non-zero rather than silently
                    # reporting success with messages left unforwarded.
                    if abandoned:
                        label = f"{src} ({con_name or real_name}) [{abandon_reason}]"
                        logging.error(f"Channel incomplete: {label}")
                        unavailable_channels.append(label)
                        progress.update(task_id, description="[bold red]Incomplete[/bold red]", visible=False)
                        continue

                    # Move the watermark past everything we looked at. Messages
                    # dropped by the filter plugin were handled by being skipped,
                    # so counting them as done is correct - and stops the same
                    # filtered messages being re-fetched on every future run.
                    if seen_id > (forward.offset or 0):
                        logging.debug(
                            f"Advancing watermark for {src}: {forward.offset} -> {seen_id}"
                        )
                        forward.offset = seen_id
                        write_config(CONFIG, persist=False)

                    finished_channels.append(f"{src} ({real_name} / {con_name})")
                    progress.update(task_id, description="[bold green]Finished[/bold green]", visible=False)
                except asyncio.CancelledError as err:
                    if _task_was_cancelled():
                        raise
                    # Spurious cancellation from a Telethon disconnect
                    # (see _task_was_cancelled): fail only this channel -
                    # other channels/accounts may still work.
                    name = forward.con_name if forward.con_name else str(src)
                    logging.error(f"Could not process connection {name} (source={src}): {type(err).__name__}: {err}")
                    unavailable_channels.append(f"{src} ({name})")
                    progress.update(task_id, description="[bold red]Failed[/bold red]", visible=False)
                    continue
                except Exception as err:
                    name = forward.con_name if forward.con_name else str(src)
                    if is_access_error(err):
                        # Not reachable at all. Standing condition, not a
                        # regression - report it but do not fail the run.
                        logging.error(
                            f"Skipping inaccessible connection {name} (source={src}): "
                            f"{type(err).__name__}: {err}"
                        )
                        skipped_channels.append(f"{src} ({name})")
                    else:
                        logging.error(f"Could not process connection {name} (source={src}): {err}")
                        unavailable_channels.append(f"{src} ({name})")
                    progress.update(task_id, description="[bold red]Failed[/bold red]", visible=False)
                    continue
    
        if get_index().enabled:
            logging.info(
                f"Dedupe index: skipped {get_index().skipped} duplicate(s) "
                "already present in their destination"
            )
        if finished_channels:
            logging.info("=== Past mode complete. Channels processed: ===")
            for ch in finished_channels:
                logging.info(f"  ✓ {ch}")
        if unavailable_channels:
            logging.error("=== Channels that failed while forwarding: ===")
            for ch in unavailable_channels:
                logging.error(f"  ✗ {ch}")
        if skipped_channels:
            logging.warning("=== Inaccessible channels (skipped, needs re-join): ===")
            for ch in skipped_channels:
                logging.warning(f"  ⊘ {ch}")
        return unavailable_channels
    finally:
        for client in clients:
            await client.disconnect()