'''Telegram bot that (primarily) attempts to perform url hacks to get around paywalls'''


__version__ = '2.17.2'


import asyncio
import functools
import html
import logging
import pprint
import sys
import time
import traceback
import subprocess
from io import BytesIO
from urllib.parse import urlsplit
from datetime import datetime, timezone, timedelta

import httpcloak
from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import Application, CommandHandler, ContextTypes, CallbackContext, MessageHandler, PicklePersistence, filters
from telegram.helpers import mention_html, create_deep_linked_url
from tldextract import extract
from urlextract import URLExtract

from data.secrets import LIST_OF_ADMINS, TOKEN  # If it crashed here it's because you didn't create secrets.py correctly (or at all). Or you didn't pass docker run -v /full/path/to/data/:/home/botuser/data/


logging.basicConfig(format='%(asctime)s - %(levelname)s %(message)s', level=logging.INFO)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)


# logging
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Log the error and send a telegram message to notify the developer.'''
    logger.error(msg="Exception while handling an update:", exc_info=context.error)

    if not isinstance(update, Update):
        return

    trace = "".join(traceback.format_exception(None, context.error, context.error.__traceback__))
    user_info = ""
    if update.effective_user:
        user_info += f' when {mention_html(update.effective_user.id, update.effective_user.first_name)}'  # If it blows up here it's possibly because you've used python < 3.6
    if update.effective_chat:
        if update.effective_chat.title:
            user_info += f' in the chat <i>{html.escape(str(update.effective_chat.title))}</i>'
        if update.effective_chat.username:
            user_info += f' (@{update.effective_chat.username})'

    text = update.effective_message.text if update.effective_message else None

    message = f"Hey.\n The error <code>{type(context.error).__name__}: {html.escape(str(context.error))}</code> happened{user_info} said <code>{text}</code>.\n\n<pre><code class='language-python'>{html.escape(trace)}</code></pre>"

    for admin_id in LIST_OF_ADMINS:
        await context.bot.send_message(chat_id=admin_id, text=message, parse_mode=ParseMode.HTML)


# decorators
def log(func):
    '''Decorator to log who said what to the bot'''
    @functools.wraps(func)
    async def wrapped(update, context, *args, **kwargs):
        message = update.effective_message
        sender = update.effective_user or (message.sender_chat if message else None)  # effective_user is None for channel posts
        name = getattr(sender, 'username', None)
        sender_id = getattr(sender, 'id', None)
        logging.info(f'{name} ({sender_id}) said:\n{message.text if message else None}')
        logging.info(f'Function {func.__name__}() called')

        # # Detailed debug info
        # logging.info(f'Full update data: {update}')
        # logging.info(f'update.message: {bool(update.message)}')
        # logging.info(f'update.edited_message: {bool(update.edited_message)}')

        return await func(update, context, *args, **kwargs)
    return wrapped


def drop_edits(func):
    '''Decorator to ignore edited messages'''
    @functools.wraps(func)
    async def wrapped(update, context, *args, **kwargs):
        if update.edited_message:
            return  # Do nothing
        return await func(update, context, *args, **kwargs)
    return wrapped


def timer(func):
    '''Decorator to measure how long a function ran. Need to uncomment the logging line to see results'''
    @functools.wraps(func)
    async def wrapped(*args, **kwargs):
        t1 = time.monotonic() # perf_counter() ?
        result = await func(*args, **kwargs)
        t2 = time.monotonic()
        # logging.info(f'Function {func.__name__!r} executed in {(t2-t1):.4f}s')
        return result
    return wrapped


def snitch(func):
    '''Decorator to catch and handle errors that come up in the individual bypasses'''
    @functools.wraps(func)
    async def wrapped(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except Exception as e:
            trace = "".join(traceback.format_tb(e.__traceback__))
            logging.warning(f"{type(e).__name__}: {e}\n{trace}")
    return wrapped


def send_typing_action(func):
    '''Decorator to send typing action while processing func command'''
    @functools.wraps(func)
    async def wrapped(update, context, *args, **kwargs):
        await context.bot.send_chat_action(chat_id=update.effective_message.chat_id, action=ChatAction.TYPING)
        return await func(update, context, *args, **kwargs)
    return wrapped


# admin only commands
@log
@drop_edits
@send_typing_action
async def chat_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''See and optionally clear chat_data'''
    if context.args:
        if context.args[0] == 'clear' and len(context.args) > 1:
            context.chat_data.pop(' '.join(context.args[1:]), None)
            text = pprint.pformat(context.chat_data)
        else:
            text = '/data clear <key>'
    else:
        text = pprint.pformat(context.chat_data)

    await say(html.escape(text), update, context)


@log
@drop_edits
@send_typing_action
async def library_versions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Show installed library versions and the latest available versions online'''

    installed_result = subprocess.run(['pip', 'list', '--format=columns'], capture_output=True, text=True)
    outdated_result = subprocess.run(['pip', 'list', '--outdated', '--format=columns'], capture_output=True, text=True)

    installed_libraries = installed_result.stdout.splitlines()
    outdated_libraries = outdated_result.stdout.splitlines()

    outdated_dict = {line.split()[0]: line.split()[2] for line in outdated_libraries[2:]}

    response = [f'Python {sys.version}', '', installed_libraries[0]]  # Headers
    for line in installed_libraries[2:]:
        lib_name = line.split()[0]
        if lib_name in outdated_dict:
            response.append(f"{line} (latest: {outdated_dict[lib_name]})")
        else:
            response.append(line)

    further_instructions = ''
    if outdated_dict:
        further_instructions = "To update all outdated libraries, run:\n<code>pip list --outdated | awk 'NR>2 {print $1}' | xargs -n1 pip install -U</code>"

    text = html.escape("\n".join(response))

    if text:
        await say(f'<pre>{text}</pre>{further_instructions}', update, context)


# internal bot helper stuff
async def say(text: str, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    '''Send text to channel'''
    if text:
        logging.info(f'bot said:\n{text}')
        sent_message = await context.bot.send_message(chat_id=update.effective_message.chat_id, text=text, parse_mode=ParseMode.HTML, disable_web_page_preview=True, disable_notification=True)
        return sent_message.message_id
    return None


async def edit(text: str, message_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    '''Edit message `message_id` to say `text`. Delete entirely if `text` is blank'''
    logging.info(f'bot edited {message_id} to:\n{text}')
    if text:
        try:
            edited_message = await context.bot.edit_message_text(chat_id=update.effective_message.chat_id, message_id=message_id, text=text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return edited_message.message_id
        except BadRequest:
            logging.info('no change')
    else:
        await delete(message_id, update, context)
    return None


async def delete(message_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Remove message `message_id`'''
    await context.bot.delete_message(chat_id=update.effective_message.chat_id, message_id=message_id)
    logging.info(f'bot deleted message {message_id}')
    response_record_remove(message_id, context)


def response_record_add(incoming_id: int, response_id: int, incoming_text: str, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Track `message_id` of message that triggered the bot and `message_id` of the bot's response'''
    if response_id:
        response_record = context.chat_data.get('response record', {})
        response_record[incoming_id] = response_id
        if len(response_record) > 10:
            response_record.pop(next(iter(response_record)))  # Pop and throw away old one

        response_text_record = context.chat_data.get('response text record', {})
        response_text_record[incoming_id] = incoming_text
        if len(response_text_record) > 10:
            response_text_record.pop(next(iter(response_text_record)))

        context.chat_data['response record'] = response_record
        context.chat_data['response text record'] = response_text_record


def response_record_remove(message_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Remove deleted `message_id` from record. Does nothing if `message_id` is not in record'''
    response_record = context.chat_data.get('response record', {})
    response_text_record = context.chat_data.get('response text record', {})
    incoming_id = next((incoming_id for incoming_id, response_id in response_record.items() if response_id == message_id), None)
    response_record.pop(incoming_id, None)  # Remove from the record
    response_text_record.pop(incoming_id, None)
    context.chat_data['response record'] = response_record
    context.chat_data['response text record'] = response_text_record


def get_url(text: str | None) -> str:
    extractor = URLExtract()
    extractor.update_when_older(7)  # Gets up-to-date list of TLDs from iana.org every 7 days
    if text and (urls := extractor.find_urls(text, check_dns=True)):
        return urls[0]
    else:
        return ''


def get_domain(url: str) -> str:
    '''Get the domain.tld of url. Ignore any subdomains. Is smart about things like .co.uk'''
    extract_result = extract(url)
    if extract_result.domain and extract_result.suffix:
        return f'{extract_result.domain}.{extract_result.suffix}'.lower()
    return 'no domain'


def link(url: str, text: str) -> str:
    return f'<a href="{url}">{text}</a>'


@timer
@send_typing_action
async def add_bypasses(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str, message_id: int | None = None) -> int | None:
    '''Puts together links with various bypass strategies, posting/editing progressively as they resolve.

    Posts (or edits `message_id`, if given) as soon as the first bypass resolves, then edits in
    additional bypasses as they complete, throttled to at most one edit per second. If nothing
    ever resolves and `message_id` was given, that stale message is deleted.

    Returns the id of the message holding the results, or None if nothing was posted/left.
    '''
    if not url:
        if message_id:
            await delete(message_id, update, context)
        return None
    if not url.startswith('http'):
        url = f'http://{url}'

    bypass_names = (
        (rick_roll, 'Experimental'),
        (wayback, 'Wayback Machine'),
        (archive_is, 'archive.is'),
        (ghostarchive, 'Ghost Archive'),
        (megalodon, 'megalodon.jp'),
        (removepaywall, 'Remove Paywall'),
        (printfriendly, 'Print Friendly'),
        (wallhopio, 'wallhop.io'),
        (lite_mode, 'Lite Mode'),
        (twitter, 'Twitter Embed'),
        (nitter, 'Twiiit')
    )
    bypasses, bp_texts = zip(*bypass_names)

    def get_session() -> httpcloak.Session:
        try:
            return httpcloak.Session.load("data/session.json", timeout=7) #, ech_config_domain="cloudflare-ech.com")
        except Exception:
            return httpcloak.Session(preset="chrome-latest", timeout=7) #, ech_config_domain="cloudflare-ech.com")

    MIN_EDIT_INTERVAL = 1  # seconds between edits of the same message, to stay clear of telegram's rate limit

    results: list[str | None] = [None] * len(bypasses)

    def render() -> str:
        return '\n\n'.join(link(result, text) for result, text in zip(results, bp_texts) if result)

    with get_session() as session:
        session.refresh()
        tasks = {asyncio.ensure_future(bypass(url, session)): i for i, bypass in enumerate(bypasses)}
        pending = set(tasks)
        last_edit = 0.0
        shown_anything = False

        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                results[tasks[task]] = task.result()

            if not any(results):
                continue  # nothing real to show yet - keep waiting silently

            now = time.monotonic()
            is_last = not pending

            if not shown_anything or is_last or now - last_edit >= MIN_EDIT_INTERVAL:
                if message_id is None:
                    message_id = await say(render(), update, context)
                else:
                    message_id = await edit(render(), message_id, update, context)
                shown_anything = True
                last_edit = now

        session.save("data/session.json")

    if not shown_anything and message_id:
        await delete(message_id, update, context)
        return None

    return message_id


# bypasses
@timer
@snitch
async def rick_roll(url: str, session: httpcloak.Session) -> str | None:
    '''Rickrolls for April 1st'''
    def is_april_fools():
        utc_now = datetime.now(timezone.utc)
        start_time_utc = datetime(utc_now.year, 4, 1, 0, 0, tzinfo=timezone.utc) + timedelta(hours=-4) # EDT
        end_time_utc = datetime(utc_now.year, 4, 2, 0, 0, tzinfo=timezone.utc) + timedelta(hours=-7)   # PDT
        return start_time_utc <= utc_now <= end_time_utc

    if is_april_fools():
        return 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
    return None


@timer
@snitch
async def wayback(url: str, session: httpcloak.Session) -> str | None:
    '''Returns the url of the latest snapshot if available on wayback machine'''
    async def check_archive_org(url: str) -> str | None:
        r = await session.get_async(f'http://archive.org/wayback/available?url={url}')
        return r.json().get('archived_snapshots', {}).get('closest', {}).get('url')

    archive_org_url = await check_archive_org(url)
    if not archive_org_url:
        url = urlsplit(url)._replace(query='').geturl()  # Strip query to maybe canonicalize url
        archive_org_url = await check_archive_org(url)
    return archive_org_url


@timer
@snitch
async def archive_is(url: str, session: httpcloak.Session) -> str | None:
    '''Returns the url for this page at archive.is if it exists'''
    # List of TLDs they have: .is .ph .md .li .vn .fo .today
    async def check_archive_is(url: str) -> str | None:
        r = await session.get_async(f'https://archive.is/timemap/{url}')
        if r.status_code == 200:
            return f'https://archive.is/newest/{url}'
        return None

    archive_is_url = await check_archive_is(url)
    if not archive_is_url:
        url = urlsplit(url)._replace(query='').geturl()  # Strip query to maybe canonicalize url
        archive_is_url = await check_archive_is(url)
    return archive_is_url


@timer
@snitch
async def ghostarchive(url: str, session: httpcloak.Session) -> str | None:
    '''Returns the url for this page at ghostarchive.org if it exists'''
    ghostarchive_url = f'https://ghostarchive.org/search?term={url}'
    r = await session.get_async(ghostarchive_url)
    r.raise_for_status()
    if 'No archives for that site.' in r.text:
        return None
    start = r.text.find('<a href="/archive/')
    if start == -1: return None
    end = r.text.find('">', start)
    path = r.text[start+len('<a href="'):end]
    if path:
        return f'https://ghostarchive.org{path}'
    return None


@timer
@snitch
async def megalodon(url: str, session: httpcloak.Session) -> str | None:
    '''Returns the url of this page if available on megalodon.jp'''
    r = await session.get_async(f'https://megalodon.jp/pc/main?url={url}')
    r.raise_for_status()
    start = r.text.find('<a href="https://megalodon.jp/20')
    if start == -1: return None
    end = r.text.find('" target="_top"', start)
    megalodon_url = r.text[start+len('<a href="'):end]
    return megalodon_url


@timer
@snitch
async def removepaywall(url: str, session: httpcloak.Session) -> str | None:
    '''Run url through removepaywall.com if original url actually returns anything'''
    removepaywall_url = f'https://www.removepaywall.com/search?url={url}'
    r = await session.get_async(url)
    if r.status_code > 400 and r.status_code != 402:
        r.raise_for_status()
    return removepaywall_url


@timer
@snitch
async def printfriendly(url: str, session: httpcloak.Session) -> str | None:
    '''Run url through printfriendly.com if original url actually returns anything'''
    printfriendly_url = f'https://www.printfriendly.com/print?url={url}'
    r = await session.get_async(url)
    if r.status_code > 400 and r.status_code != 402:
        r.raise_for_status()
    return printfriendly_url


@timer
@snitch
async def wallhopio(url: str, session: httpcloak.Session) -> str | None:
    '''Returns the url for this page at wallhop.io if it exists'''
    wallhopio_url = f'https://wallhop.io/{url}'
    r = await session.get_async(wallhopio_url)
    r.raise_for_status()
    return wallhopio_url


@timer
@snitch
async def lite_mode(url: str, session: httpcloak.Session) -> str | None:
    '''Converts certain news sites to their lite versions'''
    domain = get_domain(url)
    url_parts = urlsplit(url)

    if domain == 'csmonitor.com':
        lite_url = url_parts._replace(path='/text_edition/' + url_parts.path).geturl()

    elif domain == 'npr.org':
        lite_url = url_parts._replace(netloc='text.npr.org').geturl()

    elif domain == 'cnn.com':
        lite_url = url_parts._replace(netloc='lite.cnn.com').geturl()

    elif domain == 'cbc.ca':
        lite_url = url_parts._replace(path='/lite/story/' + url_parts.path.split('-')[-1]).geturl()

    else:
        lite_url = ''

    if lite_url:
        r = await session.get_async(lite_url)
        if r.status_code == 200:
            return lite_url
    return None


@timer
@snitch
async def twitter(url: str, session: httpcloak.Session) -> str | None:
    '''Converts twitter links to twitter embed links that load faster and allow logged out viewing'''
    if get_domain(url) in ('twitter.com', 'fxtwitter.com', 'x.com'):
        url_parts = urlsplit(url)
        if '/status/' in url_parts.path:
            tweet_id = url_parts.path.split('/')[-1]
            return url_parts._replace(netloc='platform.twitter.com', path='/embed/Tweet.html', query=f'id={tweet_id}').geturl()
    return None


@timer
@snitch
async def nitter(url: str, session: httpcloak.Session) -> str | None:
    '''Converts twitter links to a randomly chosen instance of nitter'''
    if get_domain(url) in ('twitter.com', 'fxtwitter.com', 'x.com'):
        return urlsplit(url)._replace(netloc='twiiit.com').geturl()
    return None


# main thing
@log
async def incoming(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Check incoming message stream for urls and put attempted bypasses on them if they are in the list of domains that need it'''
    user = update.effective_user
    if user and user.is_bot:
        return  # Ignore other bots

    response_record = context.chat_data.get('response record', {})
    response_text_record = context.chat_data.get('response text record', {})
    incoming_id = update.effective_message.message_id

    for entity in update.effective_message.entities:
        if entity.type in ['text_link']:
            entity_url = entity.url or ' '
            break
    else:
        entity_url = ' '

    incoming_text = (update.effective_message.text or '') + ' ' + entity_url
    old_text = response_text_record.get(incoming_id, '')
    if incoming_text == old_text:
        logging.info('GOT YOU! GTFO here with your broken reactions')
        return  # It's actually just a reaction on a message over one hour old. Bail out.

    if update.edited_message and incoming_id not in response_record:
        logging.info("Ignoring edited message because it's too old")
        return

    url = get_url(incoming_text)
    if url:
        context.chat_data['last url'] = incoming_id, url

    active_set = context.chat_data.get('active domains', set())
    existing_response_id = response_record.get(incoming_id)

    if get_domain(url) in active_set:
        response_id = await add_bypasses(update, context, url, message_id=existing_response_id)
    elif existing_response_id:
        await delete(existing_response_id, update, context)
        response_id = None
    else:
        response_id = None

    if response_id:
        response_record_add(incoming_id, response_id, incoming_text, context)


# user accessible commands
@log
@drop_edits
@send_typing_action
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    url = create_deep_linked_url(context.bot.username, 'yes', group=True)
    text = f'Use <a href="{url}">this link</a> to share this bot to another group.\n' \
           f'FYI, your telegram user id is <code>{update.effective_user.id}</code>, ' \
           f'this chat id is <code>{update.effective_chat.id}</code> ' \
           f'and this bot\'s user id is <code>{application.bot.id}</code>'
    await say(text, update, context)


@log
@drop_edits
@send_typing_action
async def version(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    url = 'https://raw.githubusercontent.com/Yossi/outline-tg-bot/master/VERSION'
    with httpcloak.Session(preset="chrome-latest") as client:
        r = await client.get_async(url)
    if r.text.strip() != __version__:
        await say(f'Running: {__version__}\nLatest: <a href="https://github.com/Yossi/outline-tg-bot">{r.text}</a>', update, context)
    else:
        await say(__version__, update, context)


@log
@drop_edits
@send_typing_action
async def translate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Run the page at url through google translate'''
    if update.effective_message.reply_to_message:
        url = get_url(update.effective_message.reply_to_message.text)
    else:
        url = context.chat_data.get('last url', (0, ''))[1]

    if not url:
        return

    languages = ['en']
    if context.args:
        languages = context.args

    text = []
    for lang in languages:
        text.append(link(f'https://translate.google.com/translate?tl={lang}&u={url}', f'Translation to {lang}'))

    await say('\n\n'.join(text), update, context)


@log
@drop_edits
@send_typing_action
async def include(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Add domains to the set that gets acted on'''
    incoming_text = ''
    incoming_id = 0
    response_id = None

    def include_domain(domain: str) -> str:
        if domain == 'no domain':
            return 'No domain found to include'
        active_set = context.chat_data.get('active domains', set())
        active_set.add(domain)
        context.chat_data['active domains'] = active_set
        return f"Added {domain}"

    if update.effective_message.reply_to_message:  # Add domain by replying to a message
        incoming_text = update.effective_message.reply_to_message.text or ''
        incoming_id = update.effective_message.reply_to_message.message_id
        url = get_url(incoming_text)
        domain = get_domain(url)
        if url:
            include_domain(domain)
            response_id = await add_bypasses(update, context, url)
        else:
            response_id = await say(include_domain(domain), update, context)

    elif context.args:
        responses = [include_domain(get_domain(arg)) for arg in context.args]
        response_id = await say('\n'.join(responses), update, context)

    else:
        incoming_id, url = context.chat_data.get('last url', (0, ''))
        domain = get_domain(url)
        if url:
            include_domain(domain)
            response_id = await add_bypasses(update, context, url)
        else:
            response_id = await say(include_domain(domain), update, context)

    if response_id and incoming_text:
        response_record_add(incoming_id, response_id, incoming_text, context)


@log
@drop_edits
@send_typing_action
async def remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Remove domains from the active set'''

    def remove_domain(domain: str) -> str:
        if domain == 'no domain':
            return 'No domain found to remove'
        try:
            active_set = context.chat_data.get('active domains', set())
            active_set.remove(domain)
            return f"Removed {domain}"
        except KeyError:
            return f"Failed to remove {domain}\nAlready gone? Check your spelling?"


    if update.effective_message.reply_to_message:
        incoming_text = update.effective_message.reply_to_message.text
        url = get_url(incoming_text)
        domain = get_domain(url)  # Returns string 'no domain' if none found
        text = remove_domain(domain)

    elif context.args:
        responses = []
        for domain in context.args:
            responses.append(remove_domain(domain))

        text = '\n'.join(responses)

    else:
        text = 'Usage syntax: /remove <domain.tld> or reply to a message with /remove'

    await say(html.escape(text), update, context)


@log
@drop_edits
@send_typing_action
async def list_active_domains(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Display current active domain set'''
    active_set = context.chat_data.get('active domains', set())
    text = '</code>\n<code>'.join((f'{url}' for url in sorted(active_set)))
    if not text:
        text = 'no domains yet'
    text = f"<code>{text}</code>"
    await say(text, update, context)


@log
@drop_edits
async def delete_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''If someone replies to a bot message with /delete, get rid of the message'''
    if not update.effective_message.reply_to_message:
        return

    me = await application.bot.get_me()
    bot_user_id = me.id

    reply_to_user = update.effective_message.reply_to_message.from_user
    if reply_to_user and bot_user_id == reply_to_user.id:
        target_id = update.effective_message.reply_to_message.message_id
        reply_id = update.effective_message.message_id
        try:
            await delete(target_id, update, context)
            await delete(reply_id, update, context)  # Clean up the /delete command. Only works if the bot has permission to delete others' messages
        except BadRequest:
            logging.info('Message probably too old to delete')


@log
@drop_edits
async def export_urls(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Make settings available as a text file'''
    await context.bot.send_chat_action(chat_id=update.effective_message.chat_id, action=ChatAction.UPLOAD_DOCUMENT)
    chat_id = update.effective_message.chat_id
    bio = BytesIO('\n'.join(context.chat_data.get('active domains', set())).encode('utf8'))
    bio.name = f'{chat_id}_urls_backup.txt'
    await context.bot.send_document(chat_id=chat_id, document=bio)


@log
@drop_edits
async def import_urls(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Import settings previously exported with /export'''
    chat_id = update.effective_message.chat_id
    file_name = update.effective_message.effective_attachment.file_name
    mime_type = update.effective_message.effective_attachment.mime_type
    if (file_name, mime_type) != (f'{chat_id}_urls_backup.txt', 'text/plain'):
        return

    file = await update.effective_message.effective_attachment.get_file()
    bio = BytesIO()
    await file.download_to_memory(bio)
    bio.seek(0)

    active_set = context.chat_data.get('active domains', set())

    line_ending = '\n' if ',' not in bio.read().decode() else ',\n'
    bio.seek(0)

    added_domains = []
    for domain in bio.read().decode().split(line_ending):
        if domain == get_domain(domain):
            active_set.add(domain)
            added_domains.append(domain)

    context.chat_data['active domains'] = active_set

    text = '\n'.join(added_domains)
    if text:
        await say(f'Added:\n{text}', update, context)


# bot setup
async def post_init(application: Application) -> None:
    '''Stuff that runs once on startup'''
    logging.info(f'bypass bot started as @{application.bot.username}')

    await application.bot.set_my_commands([
        ('include', 'Add recent url to active list. Other domain may be passed instead.'),
        ('list', 'Display active list.'),
        ('remove', 'Remove passed domain. Same as /list if domain not passed.'),
        ('translate', 'Translate recent url to en. Other language code(s) may be passed as well.'),
        ('delete', 'Reply to a bot message with this to delete that message.'),
        ('version', 'Show running bot version.'),
    ])

    await application.bot.set_my_description(
        'This bot will try find alternate (free) places to read the paywalled links you and your friends share. '
        'It can work in a one to one chat like this one, but is intended to be used in a group chat. '
        'The bot must be given admin rights in the group chat to be able to see all messages (Telegram rule). '
        'Once added, you post a link, then you say /include and from then on the bot will act to try to get around all links from that domain when they are posted. '
    )

    await application.bot.set_my_short_description(f'Paywall bypass finder bot {__version__}')

    await warmup_session()

    await migrate(application)


async def warmup_session() -> None:
    '''Warm up the session by making requests to popular sites to get TLS tickets'''
    with httpcloak.Session(preset="chrome-latest", timeout=5) as session:
        try:
            session.get("https://www.google.com/")
            session.get("https://www.cloudflare.com/")
            session.save("data/session.json")
            logging.info("Session warmed and saved to data/session.json")
        except Exception as e:
            logging.warning(f"Could not warm up session: {e}")


async def migrate(application: Application) -> None:
    '''Migrate chat_data to latest format'''
    for chat, data in application.chat_data.items():
        if not isinstance(data.get('active domains', set()), set):
            logging.info(f'Migrating chat {chat} to new active domains format')
            data['active domains'] = set(data['active domains'].keys())  # Strong assumption that the old format was a dict

        if not isinstance(data.get('last url', (0, '')), tuple):
            logging.info(f'Migrating chat {chat} to new last url format')
            data['last url'] = (0, data.get('last url', ''))  # Strong assumption that the old format was just a string

        context = CallbackContext(application, chat)
        context.chat_data.update(data)


async def refresh_session_task(context: ContextTypes.DEFAULT_TYPE) -> None:
    '''Run by job_queue periodically to keep session fresh'''
    logging.info("Refreshing session identity...")
    await warmup_session()


if __name__ == '__main__':
    persistence = PicklePersistence(filepath='data/bot.persist', on_flush=False)
    application = Application.builder().token(TOKEN).persistence(persistence).post_init(post_init).build()

    job_queue = application.job_queue
    job_queue.run_repeating(refresh_session_task, interval=86400, first=86400)

    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('version', version))
    application.add_handler(CommandHandler('translate', translate))
    application.add_handler(CommandHandler('include', include))
    application.add_handler(CommandHandler('remove', remove))
    application.add_handler(CommandHandler('list', list_active_domains))
    application.add_handler(CommandHandler('delete', delete_message))
    application.add_handler(CommandHandler('export', export_urls))
    application.add_handler(CommandHandler('data', chat_data, filters=filters.User(user_id=LIST_OF_ADMINS)))
    application.add_handler(CommandHandler('library_versions', library_versions, filters=filters.User(user_id=LIST_OF_ADMINS)))

    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & ~filters.UpdateType.CHANNEL_POSTS, incoming))
    application.add_handler(MessageHandler(filters.Document.TEXT, import_urls)) # filters.Caption(['/import']) &

    application.add_error_handler(error_handler)

    application.run_polling()
