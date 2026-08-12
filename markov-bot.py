import discord
import os
import random
import re
import markovify
import signal
import asyncio
from collections import deque
from dotenv import load_dotenv

# ---------- Config ----------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CORPUS_PATH = os.path.join(BASE_DIR, "corpus.txt")
ENV_PATH = os.path.join(BASE_DIR, ".env")
ANNOUNCE_CHANNEL = None    # set initial / "announcement" message channel here

# Templates, not f-strings — client.user is still None at import time, so these
# have to be formatted at send time once the gateway login has completed.
ONLINE_MESSAGE = "{user} is now online..."
OFFLINE_MESSAGE = "{user} now going offline..."

RESPONSE_CHANCE = 0.03
MIN_WORDS_TO_LEARN = 2     # skip super-short messages
REBUILD_EVERY_N = 50       # rebuild the model every N new messages learned
STATE_SIZE = 2             # Markov order: 2 = sweet spot, 1 = chaos, 3 = parroty
ACTIVE_CHANNELS = []       # [] = everywhere the bot can see; else list channel IDs

MAX_CORPUS_BYTES = 5 * 1024 * 1024   # 5 MB ceiling — rebuilds re-read the whole file
CORPUS_KEEP_RATIO = 0.8              # when trimming, keep the newest 80% of lines

KEYWORD_REPLIES = {
   # "keyword1": "reply1",
   # "keyword2": "reply2",
   # "keyword3": "reply3",
   # "keyword4": "reply4",
   # "keyword5": "reply5"
}

# ---------- Setup ----------
intents = discord.Intents.default()
intents.message_content = True
# Generated text can contain mention tokens it learned from the corpus — never
# let the bot resolve them into real pings.
client = discord.Client(
    intents=intents,
    allowed_mentions=discord.AllowedMentions.none(),
)

model = None
RECENT_OUTPUTS_MAX = 20      # remember the last N generated sentences
recent_outputs = deque(maxlen=RECENT_OUTPUTS_MAX)
messages_since_rebuild = 0
URL_REGEX = re.compile(r"https?://\S+")
# <@123>/<@!123> user, <@&123> role, <#123> channel, <:n:123>/<a:n:123> emoji,
# </cmd:123> slash command, <t:123:R> timestamp
MENTION_REGEX = re.compile(
    r"<(?:@[!&]?\d+|#\d+|a?:[A-Za-z0-9_]+:\d+|/[^:>]+:\d+|t:\d+(?::[tTdDfFR])?)>"
)
EVERYONE_REGEX = re.compile(r"@(?:everyone|here)\b")

# ---------- Helpers ----------
def clean_message(text):
    text = URL_REGEX.sub("", text)       # strip URLs — they poison the chain
    text = MENTION_REGEX.sub("", text)   # strip mention/emoji/channel tokens
    text = EVERYONE_REGEX.sub("", text)  # @everyone / @here never enter the corpus
    return " ".join(text.split())        # collapse whitespace

def is_learnable(text):
    if not text:
        return False
    if text.startswith(("!", "/", ".")):  # skip bot commands
        return False
    if len(text.split()) < MIN_WORDS_TO_LEARN:
        return False
    return True

def ensure_corpus_writable():
    """Create corpus.txt if absent and confirm we can write to it.

    Otherwise the first append fails inside on_message, where discord.py just
    logs it — the bot looks healthy but silently never learns anything.
    """
    try:
        with open(CORPUS_PATH, "a", encoding="utf-8"):
            pass
        return True
    except OSError as e:
        print(f"Cannot write to corpus at {CORPUS_PATH}: {e}")
        print("The bot needs write access to its own directory in order to learn.")
        return False

def append_to_corpus(text):
    with open(CORPUS_PATH, "a", encoding="utf-8") as f:
        f.write(text + "\n")

def trim_corpus():
    """Drop the oldest lines once corpus.txt outgrows MAX_CORPUS_BYTES.

    Every rebuild re-reads and re-parses this file, so an uncapped corpus
    turns into a growing stall on the event loop.
    """
    try:
        if os.path.getsize(CORPUS_PATH) <= MAX_CORPUS_BYTES:
            return
    except OSError:
        return
    with open(CORPUS_PATH, "r", encoding="utf-8") as f:
        lines = f.readlines()
    keep = max(1, int(len(lines) * CORPUS_KEEP_RATIO))
    with open(CORPUS_PATH, "w", encoding="utf-8") as f:
        f.writelines(lines[-keep:])
    print(f"Corpus trimmed: {len(lines)} -> {keep} lines")

def rebuild_model():
    global model
    if not os.path.exists(CORPUS_PATH):
        model = None
        return
    with open(CORPUS_PATH, "r", encoding="utf-8") as f:
        corpus = f.read()
    if len(corpus.split()) < 20:          # markovify needs some minimum text
        model = None
        return
    try:
        model = markovify.NewlineText(corpus, state_size=STATE_SIZE)
    except Exception as e:
        print(f"Rebuild failed: {e}")
        model = None

def generate_sentence():
    if model is None:
        return None
    fallback = None
    for _ in range(20):                           # try harder than before
        s = model.make_sentence(tries=50)
        if not s:
            continue
        if s not in recent_outputs:
            recent_outputs.append(s)
            return s
        fallback = s                              # keep one in case nothing fresh shows up
    # Couldn't find anything fresh after 20 tries — return what we have rather than nothing
    if fallback:
        recent_outputs.append(fallback)
    return fallback

# ---------- Events ----------
_announced = False

@client.event
async def on_ready():
    global _announced
    print(f"~ MARKOV-BOT online as {client.user} ~")
    rebuild_model()
    print(f"Model Loaded?: {'Yes' if model else 'No (Corpus too Small)!'}")

    if ANNOUNCE_CHANNEL and not _announced:
        channel = client.get_channel(ANNOUNCE_CHANNEL)
        if channel:
            try:
                await channel.send(ONLINE_MESSAGE.format(user=client.user))
                _announced = True
            except Exception as e:
                print(f"Could not send online message: {e}")
        else:
            print(f"Announce channel {ANNOUNCE_CHANNEL} not found.")


@client.event
async def on_message(message):
    global messages_since_rebuild

    if message.author.bot:
        return
    if message.guild is None:   # ignore DMs — private chats stay out of the corpus
        return
    if ACTIVE_CHANNELS and message.channel.id not in ACTIVE_CHANNELS:
        return

    content = clean_message(message.content)

    # Forced triggers: ping the bot, or start a message with "!markov"
    forced = (
        client.user in message.mentions
        or content.lower().startswith("!markov")
    )

    # Learn from anything worth learning from (still applies even if we
    # respond with a keyword preset — the message itself is fair corpus)
    if is_learnable(content):
        append_to_corpus(content)
        messages_since_rebuild += 1
        if messages_since_rebuild >= REBUILD_EVERY_N:
            trim_corpus()
            rebuild_model()
            messages_since_rebuild = 0

    # ---------- Response logic, in priority order ----------

    # 1. Forced Markov: explicit user command always wins
    if forced:
        if model is None:
            rebuild_model()
        sentence = generate_sentence()
        if sentence:
            await message.channel.send(sentence)
        else:
            await message.channel.send("(Not enough data learned yet)!")
        return

    # 2. Keyword preset reply
    content_lower = content.lower()
    raw_lower = message.content.lower()   # clean_message strips mentions; match those here
    for keyword, reply in KEYWORD_REPLIES.items():
        kw_lower = keyword.lower()
        if kw_lower.startswith("<@") and kw_lower.endswith(">"):
            # Discord mention — substring match, no word boundaries
            if kw_lower in raw_lower:
                await message.channel.send(reply)
                return
        else:
            # Regular word — match whole words only
            if re.search(rf"\b{re.escape(kw_lower)}\b", content_lower):
                await message.channel.send(reply)
                return

    # 3. Random Markov proc
    if random.random() < RESPONSE_CHANCE:
        if model is None:
            rebuild_model()
        sentence = generate_sentence()
        if sentence:
            await message.channel.send(sentence)


# ---------- Run ----------
async def shutdown():
    if ANNOUNCE_CHANNEL:
        channel = client.get_channel(ANNOUNCE_CHANNEL)
        if channel:
            try:
                await channel.send(OFFLINE_MESSAGE.format(user=client.user))
            except Exception as e:
                print(f"Could not send offline message: {e}")
    await client.close()

async def main():
# .env file pathing for developer's unique and chosen DISCORD_TOKEN for said Discord bot / application
    load_dotenv(ENV_PATH)

    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        print(
            "No DISCORD_TOKEN found.\n"
           f"Copy .env.example to .env (next to this script, at {ENV_PATH})\n"
            "and paste in the bot token from your Discord application."
        )
        return

    if not ensure_corpus_writable():
        return

    loop = asyncio.get_running_loop()
    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):        # POSIX only
        signals.append(signal.SIGHUP)
    for sig in signals:
        try:
            loop.add_signal_handler(sig, lambda: asyncio.create_task(shutdown()))
        except NotImplementedError:
            # Windows event loops don't implement add_signal_handler. Ctrl+C still
            # raises KeyboardInterrupt though, so we just skip the graceful offline message.
            pass

    try:
        await client.start(token)
    except asyncio.CancelledError:
        pass


asyncio.run(main())
