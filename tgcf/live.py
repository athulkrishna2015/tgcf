"""The module responsible for operating tgcf in live mode."""

import logging
import sys
from typing import Union

from telethon import TelegramClient, events, functions, types
from telethon.tl.custom.message import Message

from tgcf import config, const
from tgcf import storage as st
from tgcf.bot import get_events
from tgcf.config import CONFIG, get_SESSION
from tgcf.dedupe_index import get_index
from tgcf.plugins import apply_plugins
from tgcf.utils import clean_session_files, send_message, get_proxy_config, update_proxies_from_channel


async def new_message_handler(event: Union[Message, events.NewMessage]) -> None:
    """Process new incoming messages."""
    chat_id = event.chat_id

    if chat_id not in config.from_to:
        return
    logging.info(f"New message received in {chat_id}")
    message = event.message

    event_uid = st.EventUid(event)

    length = len(st.stored)
    exceeding = length - const.KEEP_LAST_MANY

    if exceeding > 0:
        for key in st.stored:
            del st.stored[key]
            break

    dest = config.from_to.get(chat_id)
    if not dest:
        return

    tm = await apply_plugins(message)
    if not tm:
        return

    r_event_uid = None
    if event.is_reply:
        r_event = st.DummyEvent(chat_id, event.reply_to_msg_id)
        r_event_uid = st.EventUid(r_event)

    st.stored[event_uid] = {}
    index = get_index()
    for d in dest:
        if index.seen(d, message):
            index.skipped += 1
            continue
        if event.is_reply and r_event_uid in st.stored:
            r_stored = st.stored.get(r_event_uid)
            if r_stored:
                tm.reply_to = r_stored.get(d)
        fwded_msg = await send_message(d, tm)
        index.add(d, message)
        index.add(d, fwded_msg)
        st.stored[event_uid].update({d: fwded_msg})
    tm.clear()


async def edited_message_handler(event) -> None:
    """Handle message edits."""
    message = event.message

    chat_id = event.chat_id

    if chat_id not in config.from_to:
        return

    logging.info(f"Message edited in {chat_id}")

    event_uid = st.EventUid(event)

    tm = await apply_plugins(message)

    if not tm:
        return

    fwded_msgs = st.stored.get(event_uid)

    if fwded_msgs:
        for _, msg in fwded_msgs.items():
            if config.CONFIG.live.delete_on_edit == message.text:
                await msg.delete()
                await message.delete()
            else:
                await msg.edit(tm.text)
        return

    dest = config.from_to.get(chat_id)
    if not dest:
        return

    for d in dest:
        await send_message(d, tm)
    tm.clear()


async def deleted_message_handler(event):
    """Handle message deletes."""
    chat_id = event.chat_id
    if chat_id not in config.from_to:
        return

    logging.info(f"Message deleted in {chat_id}")

    event_uid = st.EventUid(event)
    fwded_msgs = st.stored.get(event_uid)
    if fwded_msgs:
        for _, msg in fwded_msgs.items():
            await msg.delete()
        return


ALL_EVENTS = {
    "new": (new_message_handler, events.NewMessage()),
    "edited": (edited_message_handler, events.MessageEdited()),
    "deleted": (deleted_message_handler, events.MessageDeleted()),
}


async def start_sync() -> None:
    """Start tgcf live sync."""
    # clear past session files
    clean_session_files()

    SESSION = get_SESSION()
    client = None
    max_retries = 10
    for attempt in range(max_retries):
        client = TelegramClient(
            SESSION,
            CONFIG.login.API_ID,
            CONFIG.login.API_HASH,
            sequential_updates=CONFIG.live.sequential_updates,
            connection_retries=2,
            retry_delay=2,
            auto_reconnect=False,
            **get_proxy_config(),
        )
        try:
            if CONFIG.login.user_type == 0:
                if CONFIG.login.BOT_TOKEN == "":
                    logging.warning("Bot token not found, but login type is set to bot.")
                    sys.exit()
                await client.start(bot_token=CONFIG.login.BOT_TOKEN)
            else:
                await client.start()
            
            # Set connection retries to infinite for live mode runtime
            client._connection_retries = -1
            client._retry_delay = 30
            client._auto_reconnect = True
            
            import asyncio
            asyncio.create_task(update_proxies_from_channel(client))
            break  # Success!
        except Exception as e:
            logging.warning(f"Connection attempt {attempt + 1} failed: {e}")
            from tgcf.utils import invalidate_proxy
            invalidate_proxy()
            try:
                await client.disconnect()
            except Exception:
                pass
            if attempt == max_retries - 1:
                logging.error("Failed to connect after all proxy retries.")
                raise e
            logging.info("Retrying with a different proxy...")

    config.is_bot = await client.is_bot()
    logging.info(f"config.is_bot={config.is_bot}")
    command_events = get_events()

    await config.load_admins(client)

    ALL_EVENTS.update(command_events)

    for key, val in ALL_EVENTS.items():
        if config.CONFIG.live.delete_sync is False and key == "deleted":
            continue
        client.add_event_handler(*val)
        logging.info(f"Added event handler for {key}")

    if config.is_bot and const.REGISTER_COMMANDS:
        await client(
            functions.bots.SetBotCommandsRequest(
                scope=types.BotCommandScopeDefault(),
                lang_code="en",
                commands=[
                    types.BotCommand(command=key, description=value)
                    for key, value in const.COMMANDS.items()
                ],
            )
        )
    config.from_to = await config.load_from_to(client, config.CONFIG.forwards)
    await client.run_until_disconnected()
