#!/usr/bin/env python3
"""Voice command matcher for the Echo Show 5 listener: Claude, Spotify and the dog watcher.

Pure Python 3 stdlib, no imports from the listener. One entry point:

    match(transcript, ctx=None) -> (intent, args)      intent is None when the phrase is not ours
                                                        (the listener then asks Home Assistant)

`ctx` decides the short ambiguous words ("stop", "yes", "cancel"):
    pending_confirm  a spoken confirmation is waiting ("Send it? Say yes or no.")
    claude_inflight  a "Claude, ..." question is being answered right now
    music_playing    Spotify is playing on the Echo
    sleep_timer      a music sleep timer is set
    timer_alert      a kitchen timer is ringing (stop/cancel/okay/yes/no silence it: timer.ack)
    dog_alert        a one-shot dog alert is set

Speech-to-text (Parakeet) mishears "Claude" as clog/cloud/clawed/clod... and "Spotify" as
"spotty fy"/"spot a fy"; both are folded to the real word before matching (see canonical()).

Helpers the listener can reuse: parse_session_ref(), resolve_session(), parse_duration(),
volume_target(), is_destructive().
Run the tests: python3 -I test_voice_commands.py
"""
from __future__ import annotations

import difflib
import os
import re

# ------------------------------------------------------------------ aliases
CLAUDE_ALIASES = ("claude", "claud", "claude's", "clod", "clawed", "clawd", "claw", "klaud", "klod",
                  "claudia", "clog", "clot", "clode", "cloud", "clowd", "clued", "glod", "plod")
# "cloud" is a real word: it is not taken for Claude when one of these follows it
CLOUD_KEEP = {"cover", "storage", "computing", "drive", "backup", "server", "servers", "service",
              "services", "bank", "nine", "layer", "base", "account", "provider"}
SPOTIFY_RE = re.compile(r"\b(?:spotify|spotifi|spotifies|spotty ?fy|spotty ?fi|spot a ?fy|spot a fly"
                        r"|spot (?:if|of|a|ify) ?(?:i|eye|fi|fy|five)?|spotted ?fly|potify|spot ?ify)\b")
DOG_ALIASES = ("dog", "dogs", "doggy", "doggie", "doggo", "dawg", "pup", "puppy", "pooch")
# the dog's own name(s), e.g. VOICE_DOG_NAMES="biscuit,biscuits"
DOG_NAMES = tuple(n.strip().lower() for n in os.environ.get("VOICE_DOG_NAMES", "").split(",") if n.strip())

WAKE_RE = re.compile(r"^\W*(?:(?:hey|hi|ok|okay|a)\s+)?(?:jarvis|jervis|travis|jarvi)\b[\s,.!?]*", re.I)

LEAD_FILLERS = ("hey", "ok", "okay", "so", "um", "uh", "erm", "please", "can you", "could you",
                "would you", "will you", "can i get you to", "i want you to", "i need you to",
                "go ahead and", "just", "now")
TAIL_FILLERS = ("please", "thanks", "thank you", "for me", "right now", "now", "real quick")

NUM_WORDS = {"zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
             "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
             "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
             "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
             "seventy": 70, "eighty": 80, "ninety": 90, "a": 1, "an": 1}
ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
            "eighth": 8, "ninth": 9, "tenth": 10, "last": -1}
# spoken letter names, for session names like nova-ff / nova-7c
LETTERS = {"a": "a", "ay": "a", "eh": "a", "b": "b", "be": "b", "bee": "b", "c": "c", "see": "c",
           "sea": "c", "si": "c", "d": "d", "dee": "d", "e": "e", "ee": "e", "f": "f", "ef": "f",
           "eff": "f", "ff": "ff", "effs": "f"}


_HALF_NUM = re.compile(r"\b(\d{1,3})\.5(?=[ -]?(?:hours?|hrs?|minutes?|mins?|seconds?|secs?)\b)")     # "1.5 hours"


def normalize(text: str) -> str:
    """lower case, wake word gone, contractions opened, punctuation gone, single spaces."""
    t = WAKE_RE.sub("", (text or "").replace("’", "'").replace("‘", "'")).lower()
    t = _HALF_NUM.sub(lambda m: f"{m[1]} and a half" if int(m[1]) else "half an", t)   # before the point is dropped
    t = t.replace("%", " percent ").replace("-", " ")
    t = re.sub(r"\bfullscreen\b", "full screen", t)
    t = re.sub(r"\b(what|where|who|how|when|that|it|there|here|this|whats|let)'s\b",
               lambda m: m.group(1) + (" us" if m.group(1) == "let" else " is"), t)
    t = re.sub(r"\bwhats\b", "what is", t)
    t = re.sub(r"\bwheres\b", "where is", t)
    t = re.sub(r"\bwhos\b", "who is", t)
    t = re.sub(r"\bcan't\b|\bcannot\b", "can not", t)
    t = re.sub(r"\bwon't\b", "will not", t)
    t = re.sub(r"n't\b", " not", t)
    t = re.sub(r"'re\b", " are", t)
    t = re.sub(r"'d\b", " would", t)
    t = re.sub(r"'ll\b", " will", t)
    t = re.sub(r"'m\b", " am", t)
    t = re.sub(r"'s\b", "s", t)            # dog's -> dogs, nova ff's -> nova ffs
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    return " ".join(t.split())


# Qwen3-ASR (voice-model survey 2026-11-23) writes a spoken command verb in the past tense or as a
# homophone: "Played." for "play", "Paused the dog watcher.", "Approved session FF.", "Summarized today.",
# "Cue up Bohemian Rhapsody." Only the FIRST word is folded back; a command never starts in the past tense.
LEAD_VERB_FOLD = {"played": "play", "paused": "pause", "approved": "approve", "summarized": "summarize",
                  "summarised": "summarize", "skipped": "skip", "stopped": "stop", "resumed": "resume",
                  "cued": "queue", "cue": "queue", "q": "queue", "queued": "queue", "denied": "deny",
                  "rejected": "reject", "shuffled": "shuffle", "unpaused": "unpause"}


def fold_lead_verb(t: str) -> str:
    """'played' -> 'play' etc. on the first word of a normalized command (see LEAD_VERB_FOLD)."""
    w = t.split(" ", 1)
    if w and w[0] in LEAD_VERB_FOLD:
        w[0] = LEAD_VERB_FOLD[w[0]]
        return " ".join(w)
    return t


def canonical(text: str) -> str:
    """normalize() plus the mishearing aliases folded to claude / spotify / dog."""
    t = fold_lead_verb(SPOTIFY_RE.sub("spotify", normalize(text)))
    words = t.split()
    out = []
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if w.endswith("s") and w[:-1] in CLAUDE_ALIASES and w not in ("clouds", "claws", "clogs", "clots"):
            w = w[:-1]              # "clawed's" -> "claweds" -> clawed (possessive)
        if w in CLAUDE_ALIASES or w in ("claudes", "clogged"):
            if w in RISKY_ALIASES and (nxt in CLOUD_KEEP or (i > 0 and not _claude_context(words, i))):
                out.append(w)       # "is the drain clogged", "the cloud cover": real words mid-sentence
            else:
                out.append("claude")
        elif w in DOG_ALIASES or w in DOG_NAMES:
            out.append("dog")
        elif w in ("dogwatch", "dogwatcher"):
            out.extend(["dog", "watcher"] if w == "dogwatcher" else ["dog", "watch"])
        else:
            out.append(w)
    return " ".join(out)


RISKY_ALIASES = {"cloud", "clowd", "clogged", "claw", "plod", "glod", "clued", "clot"}
CLAUDE_VERBS = ("open", "show", "launch", "tell", "ask", "to", "hey", "ok", "okay", "is", "does", "did", "has",
                "what", "switch", "close", "exit", "start", "never", "mind", "pull", "up")


def _claude_context(words, i):
    """A risky alias ('cloud', 'clogged'...) mid-sentence is Claude only right after a verb that
    goes with Claude ('open cloud', 'is cloud busy', 'what is cloud doing') or 'the' after one
    ('open the cloud', 'show the cloud dashboard')."""
    prev = words[i - 1]
    if prev in CLAUDE_VERBS:
        return not (i + 1 < len(words) and words[i + 1] in CLOUD_KEEP)
    return prev == "the" and i >= 2 and words[i - 2] in ("open", "show", "launch", "close", "exit", "to")


def strip_fillers(s: str) -> str:
    changed = True
    while changed:
        changed = False
        for f in LEAD_FILLERS:
            if s.startswith(f + " "):
                s, changed = s[len(f) + 1:], True
        for f in TAIL_FILLERS:
            if s.endswith(" " + f):
                s, changed = s[:-len(f) - 1], True
    return s


# ------------------------------------------------------------------ building blocks
TOK = (r"(?:[0-9]{1,2}[a-f]?|[a-f]{1,2}|zero|oh|one|two|three|four|five|six|seven|eight|nine|ten"
       r"|ay|eh|be|bee|see|sea|si|dee|ee|ef|eff|ffs|effs)")
TOKS = TOK + r"(?: " + TOK + r"){0,2}"
ORD = r"(?:first|second|third|fourth|fifth|sixth|seventh|last)"
# a session: "session two", "session f f", "nova f f", "nova 7 c", "the second session"
SESS = (r"(?:the )?(?:(?:(?:claude )?(?:session|agent|window|tab|worker)(?: number)?(?: nova)?|nova) (?P<ref>" + TOKS +
        r")|(?P<ord>" + ORD + r") (?:claude )?(?:session|agent|window|worker))")
NUMS = (r"(?:[0-9]{1,3}|(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?: (?:one|two|three|four|five"
        r"|six|seven|eight|nine))?|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
        r"|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|a|an|half a|half an)")
MUSIC_N = r"(?:music|song|songs|track|spotify|playback|tune|tunes|podcast|episode|audio|album|playlist)"
TIMER_NAME = r"(?!(?:a|an|the|my|our|all|every|sleep|music|spotify|song|alarm|this|that|it|for|of|to|at|minutes?|mins?|hours?|hrs?|seconds?|secs?|half|and)\b)[a-z]+(?: [a-z]+)?"
TIMER_UNIT = r"(?: |)(?:minutes?|mins?|hours?|hrs?|seconds?|secs?)(?: and (?:a )?half)?"
DOG = r"(?:the |my |our )?dog"
BED = r"(?:the |her |his |its |their |my |a )?(?:dog )?bed"
CAL = r"(?:my |the |our )?(?:family )?(?:calendar|schedule|agenda)"   # agenda intents
WDAYS = r"monday|tuesday|wednesday|thursday|friday|saturday|sunday"


def _c(p):
    return re.compile(p)


# Ordered: the first intent whose pattern fully matches wins. Contextual ones (confirm.*, bare.*)
# are decided in match().
INTENTS: list[tuple[str, list[str]]] = [
    # ---------------------------------------------------------------- confirmation (needs ctx)
    ("confirm.yes", [r"(?:yes|yeah|yep|yup|sure|okay|ok)(?: (?:please|send it|do it|go ahead|confirm|send|that is right|correct))?",
                     r"confirm|confirmed|correct|do it|go ahead|send it|send|that is right|thats right|right|affirmative"]),
    ("confirm.no", [r"(?:no|nope|nah|no thanks|no thank you|do not|dont|do not send it|dont send it|do not do it"
                    r"|wait|hold on|cancel that|scratch that)"]),
    # ---------------------------------------------------------------- bare words decided by ctx
    ("bare.stop", [r"(?:stop|pause|stop it|pause it|halt|enough|be quiet|quiet|shut up|silence)"]),
    ("bare.cancel", [r"(?:cancel|cancel it|never mind|nevermind|forget it|forget that|abort)"]),
    # ---------------------------------------------------------------- general
    ("general.repeat", [r"(?:say (?:that|it) again|repeat that|repeat|repeat yourself|what did you (?:just )?say"
                        r"|come again|pardon|pardon me|sorry what|i did not (?:hear|catch) (?:that|you)"
                        r"|can you repeat that|repeat the answer|say again)"]),
    ("general.help", [r"(?:help|what can you do|what can i say|what can i ask(?: you)?|what commands (?:are there|do you know)"
                      r"|list (?:the |your )?(?:voice )?commands|voice commands|show (?:me )?(?:the )?(?:voice )?commands"
                      r"|how do i use (?:this|you)|what do you understand)"]),
    # ---------------------------------------------------------------- Spotify volume (to HA's capped path)
    ("volume.set", [r"(?:set |change |put |make )?(?:the )?(?:music|spotify|song) volume (?:to |at )?(?P<level>" + NUMS + r"|max|maximum|full)",
                    r"(?:set|change|put|turn) (?:the )?(?:music|spotify|song) (?:volume )?(?:to|at) (?P<level>" + NUMS + r"|max|maximum|full)(?: percent)?",
                    r"(?:music|spotify) (?:at|to) (?:volume |level )?(?P<level>" + NUMS + r")",
                    r"(?:turn|crank) (?:the )?(?:music|spotify|song) (?:all the way up|to the max|up all the way|to max)(?P<level>)"]),
    ("volume.up", [r"(?:turn|crank|bump|pump) (?:the )?(?:music|spotify|song|tunes) up(?: a (?:bit|little|notch))?",
                   r"(?:turn|crank|bump) up (?:the )?(?:music|spotify|song|tunes)(?: a (?:bit|little))?",
                   r"(?:make )?(?:the )?(?:music|spotify|song) (?:louder|up|a (?:bit|little) louder)",
                   r"louder music|(?:raise|increase) (?:the )?(?:music|spotify|song) volume|(?:music|spotify) volume up"
                   r"|i can not hear (?:the )?(?:music|song)"]),
    ("volume.down", [r"(?:turn|bring) (?:the )?(?:music|spotify|song|tunes) down(?: a (?:bit|little|notch))?",
                     r"(?:turn|bring) down (?:the )?(?:music|spotify|song|tunes)(?: a (?:bit|little))?",
                     r"(?:make )?(?:the )?(?:music|spotify|song) (?:quieter|softer|down|a (?:bit|little) quieter)",
                     r"quieter music|softer music|(?:lower|decrease|reduce) (?:the )?(?:music|spotify|song) volume"
                     r"|(?:music|spotify) volume down|the music is (?:too loud|loud)"]),
    # ---------------------------------------------------------------- Spotify video (before nav.home and spotify.play)
    ("spotify.show_video", [r"(?:show|open|play|put on|bring up|pull up|start|watch)(?: me)?(?: the)?(?: podcast| podcasts| episode| episodes| spotify)?"
                            r" video(?: of (?:this|it))?(?: (?:in )?full screen| on (?:the )?screen)?",
                            r"watch (?:this|it|the podcast|the episode)(?: (?:in )?full screen| on (?:the )?screen)?",
                            r"(?:make )?(?:the )?video full screen|full screen(?: the)?(?: podcast)?(?: video)?"]),
    ("spotify.hide_video", [r"(?:hide|close|exit|minimize|minimise|get rid of|turn off|stop showing|leave)(?: the)?(?: podcast| spotify)? video",
                            r"(?:go |take me |head )?back to (?:the )?dashboard",
                            r"(?:show|open)(?: me)? (?:the )?dashboard"]),
    # ---------------------------------------------------------------- Claude
    ("nav.home", [r"(?:go|take me|bring me|head) (?:back )?(?:home|back)|go back home|back home",
                  r"(?:show|open|go to)(?: me)?(?: the)? (?:home|main)(?: dashboard| screen| page)?",
                  r"(?:home|main) (?:dashboard|screen|page)|close claude|exit claude|leave claude|hide claude",
                  r"back to (?:the )?(?:home|dashboard|main screen|main dashboard|home screen)"]),
    ("claude.open", [r"(?:open|show|launch|start|bring up|pull up|go to|switch to|display)(?: me)?(?: the)? claude"
                     r"(?: dashboard| screen| page| app| panel)?",
                     r"claude(?: dashboard| screen| page| panel)?|hey claude|hi claude",
                     # the STT often turns a clipped "open" into a filler: "and clawed", "in claude"
                     r"(?:and|an|in|on|um|uh|oh|a|the|up|opened|opening|open up) claude(?: dashboard| screen| page| app| panel)?"]),
    ("claude.sessions", [r"(?:show|list|read|tell|give)(?: me)?(?: all)?(?: of)?(?: the| my)?(?: claude)? (?:sessions|agents|workers)"
                         r"(?: (?:that are )?(?:running|open|active))?",
                         r"(?:what|which) (?:claude )?(?:sessions|agents|workers) (?:are|do i have)(?: there)?(?: running| open| active| up)?",
                         r"how many (?:claude )?(?:sessions|agents|workers)(?: (?:are|do i have))?(?: there)?(?: running| open| active)?",
                         r"(?:claude )?(?:sessions|session list)|claude sessions"]),
    ("claude.attention", [r"(?:does|do|is) (?:anything|anyone|anybody|any session|any sessions|claude|any of the sessions"
                          r"|a session|any agent|any of the agents) (?:need|needs|waiting for|waiting on|want) (?:me|my attention|my input|my help)",
                          r"(?:is )?(?:there )?(?:anything|anyone|anybody|any session) (?:waiting )?(?:for|on) me",
                          r"(?:what|who|which session|which sessions) (?:needs|need) (?:me|my attention|my input|an answer|approval)",
                          r"(?:anything|any) (?:need|needs|needing) (?:me|my attention|my input)",
                          r"any (?:questions|approvals|requests) for me|(?:are there )?any (?:questions|approvals) (?:waiting|pending)",
                          r"(?:do|does) i (?:need|have) to (?:answer|approve|check) anything",
                          r"is claude waiting(?: for me| on me)?|what is waiting (?:for|on) me|anything waiting(?: for me)?",
                          r"(?:does|do) (?:claude|the sessions|any session) have (?:a question|questions|any questions)(?: for me)?",
                          r"(?:any|are there any) (?:claude )?questions|am i needed|(?:does )?claude need me"]),
    ("claude.question_read", [r"what (?:does|is) " + SESS + r" (?:want|asking|waiting for|need)",
                              r"(?:read|tell)(?: me)? (?:the |its |the pending )?question(?: (?:from|for) " + SESS + r")?",
                              r"what (?:does|is) (?:claude|it|the session) (?:want|asking|waiting for|need)(?: from me)?",
                              r"what is the question|what question|what are they asking"]),
    ("claude.status", [r"what (?:is|are) (?:claude|the sessions|the agents|the workers|everyone|everybody|my sessions)"
                       r"(?: all)?(?: currently)? (?:working on|doing|up to|busy with)(?: right now| now| today)?",
                       r"what is " + SESS + r" (?:working on|doing|up to|busy with)(?: right now| now)?",
                       r"(?:is|are) " + SESS + r" (?:busy|working|done|finished|idle|still working|stuck)",
                       r"(?:how is|status of|status for) " + SESS + r"(?: doing)?", SESS + r" status",
                       r"(?:claude )?status|claude s status|claudes status|how is claude (?:doing|getting on)",
                       r"(?:is|are) (?:claude|the sessions) (?:busy|working|done|finished|idle|still working|stuck)",
                       r"is anything running|what is running|what is claude doing|what are you working on"]),
    ("claude.read_last", [r"(?:read|tell|give|say)(?: me)?(?: back)? (?:the |claude |its )?(?:last|latest|most recent|final) "
                          r"(?:answer|reply|response|message|output|result)(?: (?:from|of) " + SESS + r")?",
                          r"(?:read|tell)(?: me)? " + SESS + r"s? (?:last|latest) (?:answer|reply|message|response)",
                          r"what did (?:claude|it|the session) (?:say|answer|reply|write|come back with)(?: last)?",
                          r"what did " + SESS + r" (?:say|answer|reply|write)(?: last)?",
                          r"(?:claude )?read (?:that|it) back|(?:summarize|sum up) (?:the |claude )?last (?:answer|reply|message|response)"]),
    ("claude.summarize_today", [r"(?:claude )?(?:summarize|sum up|recap) (?:what (?:claude|the sessions|everyone) did )?today",
                                r"(?:claude )?(?:summarize|sum up|recap) (?:the |todays )?(?:day|work|progress)(?: today)?",
                                r"(?:claude )?(?:daily|todays) (?:summary|recap|report|progress)",
                                r"what (?:did|has) (?:claude|the sessions|everyone|the agents) (?:do|done|get done|finish|finished|work on|worked on) today",
                                r"what got done today|what happened today in claude|(?:claude )?summary of today"]),
    ("claude.logs", [r"(?:show|open|display|pull up|bring up)(?: me)?(?: the)? (?:claude )?(?:logs|log|transcript|output)"
                     r"(?: (?:for|of|from) " + SESS + r")?",
                     r"(?:show|open|display)(?: me)? " + SESS + r"s?(?: s)? (?:logs|log|transcript|output)",
                     r"show me what " + SESS + r" is doing"]),
    ("claude.select", [r"(?:claude )?(?:switch|change|go|jump|move|flip)(?: over)? to " + SESS,
                       r"(?:select|pick|choose|open|show|use)(?: me)? " + SESS,
                       SESS]),
    ("claude.deny", [r"(?:deny|reject|decline|refuse|say no to)(?: the)?(?: request| question| that| it)?(?: (?:for|from|to) " + SESS + r")?",
                     r"(?:deny|reject|decline|refuse|say no to) " + SESS,
                     r"tell " + SESS + r" no", r"(?:answer|reply) no(?: to " + SESS + r")?"]),
    ("claude.approve", [r"(?:approve|allow|accept|say yes to)(?: the)?(?: request| question| that| it)?(?: (?:for|from|to) " + SESS + r")?",
                        r"(?:approve|allow|accept|say yes to) " + SESS,
                        r"tell " + SESS + r" yes", r"(?:answer|reply) yes(?: to " + SESS + r")?"]),
    ("claude.tell", [r"(?:tell|ask|instruct) " + SESS + r" (?:to |that |about )?(?P<text>.+)",
                     r"(?:send|message|say)(?: to)? " + SESS + r"(?: that| saying)? (?P<text>.+)",
                     r"(?:tell|send|message) (?:the )?(?:current|selected|open|this) (?:claude )?session(?: to| that)? (?P<text>.+)",
                     r"(?:answer|reply to|respond to) " + SESS + r" (?:with |saying |that )?(?P<text>.+)"]),
    ("claude.stop", [r"(?:stop|cancel|abort|halt|interrupt|kill|end) (?:the )?(?:claude|claude run|current run|claude session"
                     r"|claude job|claude task|claudes run)",
                     r"claude (?:stop|cancel|abort|halt|interrupt)(?: (?:the|that|this|your) (?:run|job|task|session))?",
                     r"(?:stop|cancel|abort|halt|interrupt|kill|end) " + SESS]),
    ("claude.cancel", [r"(?:cancel|forget|never mind|nevermind|stop)(?: the| that| my)? (?:claude )?(?:question|answer|request)",
                       r"never mind claude|claude never mind|claude cancel that"]),
    ("claude.new_session", [r"(?:start|open|create|make|begin|spin up|launch) (?:a )?(?:new|fresh|another) (?:claude )?(?:session|agent|chat|conversation|worker)",
                            r"(?:claude )?new (?:claude )?(?:session|agent|chat|conversation)"]),
    # ---------------------------------------------------------------- Spotify
    ("spotify.show_app", [r"(?:show|open|bring up|pull up|launch)(?: me)?(?: the)? spotify app",
                          r"(?:put|show) spotify (?:on|in front)(?: of)?(?: the)?(?: screen)?|spotify on (?:the )?screen|spotify app"]),
    ("spotify.open", [r"(?:open|launch|start|play|show|fire up|turn on)(?: me)?(?: the)? spotify(?: app)?|spotify"]),
    ("spotify.sleep_cancel", [r"(?:cancel|stop|clear|turn off|remove|delete|kill)(?: the| my)? (?:music |spotify )?sleep timer",
                              r"(?:keep|do not stop|dont stop) (?:the )?(?:music|spotify) (?:playing|going|on)|no sleep timer"]),
    ("spotify.sleep_timer", [r"(?:stop|pause|turn off|end|kill|fade out|shut off)(?: the)? " + MUSIC_N + r" (?:in|after) (?P<dur>.+)",
                             r"(?:set )?(?:a |the )?(?:music )?sleep timer(?: for| to| of)? (?P<dur>.+)",
                             r"(?:music|spotify) off (?:in|after) (?P<dur>.+)",
                             r"(?:stop|turn off|pause) (?:the )?(?:music|spotify) (?P<dur>after (?:this|the) (?:song|track|episode))",
                             r"(?:stop playing|turn (?:it|this) off|stop) (?:in|after) (?P<dur>" + NUMS + r" (?:minutes?|mins?|hours?|hrs?).*)",
                             r"(?:play|keep playing) (?:music |spotify )?for (?:another |the next |only )?(?P<dur>" + NUMS + r" (?:more )?(?:minutes?|mins?|hours?).*)"]),
    # ---------------------------------------------------------------- kitchen timers (echo_timers.py; HA refuses timers here)
    ("timer.cancel_all", [r"(?:cancel|clear|stop|delete|remove|turn off|kill|reset)(?: all| every)(?: of)?(?: my| the| our)?(?: running| active)? timers?",
                          r"(?:cancel|clear|stop|delete|remove|kill) (?:my |the |our )?timers"]),
    ("timer.add", [r"(?:add|give|put|extend)(?: it| me)? (?P<dur>.+?" + TIMER_UNIT + r") (?:more )?(?:to|on) (?:the |my )?(?:(?P<name>" + TIMER_NAME + r") )?timer",
                   r"(?:add|give|extend) (?:the |my )?(?:(?P<name>" + TIMER_NAME + r") )?timer (?P<dur>.+?" + TIMER_UNIT + r")(?: more)?",
                   r"(?:add|give|put) (?P<dur>.+?" + TIMER_UNIT + r") (?:more )?(?:to|on) (?:the )?(?P<name>" + TIMER_NAME + r")"]),
    ("timer.cancel", [r"(?:cancel|stop|delete|remove|clear|kill|turn off|end|reset)(?: the| my| our)? (?:(?P<name>" + TIMER_NAME + r") )?timer"]),
    ("timer.left", [r"(?:how (?:much )?(?:time|long)(?: is| are)?(?: there)?(?: left| remaining| to go)(?: (?:on|for|in|until|before) (?:the |my )?(?:(?P<name>" + TIMER_NAME + r") )?timer)?)",
                    r"(?:how (?:much )?(?:time|long) (?:is |are )?(?:left|remaining) (?:on|for|in) (?:the |my )?(?:(?P<name>" + TIMER_NAME + r") )?timer)",
                    r"(?:what|which) timers (?:are |do i have )?(?:running|set|going|active|on)",
                    r"(?:check|show|list)(?: me)?(?: the| my)?(?: (?P<name>" + TIMER_NAME + r"))? timers?",
                    r"(?:how (?:much )?(?:time|long)) (?:is )?(?:left|remaining) (?:on|for) (?:the |my )?(?P<name2>" + TIMER_NAME + r")"]),
    ("timer.set", [r"(?:(?:set|start|make|create|begin|put on|give me|get)(?: me)?(?: up)? )?(?:a |an )?(?P<dur>.+?" + TIMER_UNIT + r") timer (?:called |named |for the |for )(?:the )?(?P<name2>" + TIMER_NAME + r")(?: timer)?",
                   r"(?:(?:set|start|make|create|begin|put on|give me|get)(?: me)?(?: up)? )?(?:a |an |the |my )?(?:(?P<name>" + TIMER_NAME + r") )?timer(?: for| of| to| at)? (?P<dur>.+)",
                   r"(?:(?:set|start|make|create|begin|put on|give me|get)(?: me)?(?: up)? )?(?:a |an )(?P<dur>.+?" + TIMER_UNIT + r") (?:(?P<name3>" + TIMER_NAME + r") )?timer",
                   r"(?:set|start|make|create)(?: me)?(?: a| an)? (?:(?P<name>" + TIMER_NAME + r") )?timer"]),
    ("spotify.seek", [r"(?P<verb>skip|jump|go|fast forward|move|rewind|back up|scrub)(?: (?P<dir>ahead|forward|forwards|back|backward|backwards))?"
                      r"(?: by)? (?P<n>" + NUMS + r") (?P<unit>seconds?|secs?|minutes?|mins?)",
                      r"(?P<verb>fast forward|rewind|skip ahead|skip forward|skip back|jump ahead|jump back|go back a bit|skip a bit"
                      r"|forward a bit|back a bit)(?: a (?:bit|little))?"]),
    ("spotify.restart", [r"(?:restart|replay|rewind)(?: (?:the|this))? (?:song|track|episode)",
                         r"(?:start|play)(?: (?:the|this))? (?:song|track|episode) (?:over|again|from the (?:beginning|start|top))",
                         r"start (?:it )?over|from the top|from the beginning|back to the (?:start|beginning)(?: of the song)?",
                         r"play (?:this|the song|it|this song) from the (?:beginning|start|top)"]),
    ("spotify.play_again", [r"play (?:it|that|that song|that one|this|the last song|the song) again|(?:replay|repeat) (?:that|the last|the previous) (?:song|track)",
                            r"(?:i want to hear|let me hear|lets hear|let us hear) (?:that|it) again|again please|play again"]),
    ("spotify.pause", [r"(?:pause|stop|halt|kill|mute|hold)(?: the| this| that| my)? (?:music|song|track|spotify|playback|tune|tunes|podcast|episode|audio|album|playlist)",
                       r"(?:pause|stop) (?:playing|spotify|the spotify)|spotify (?:pause|stop|off)",
                       r"turn (?:the )?music off|turn off (?:the )?(?:music|spotify)|music off|shut (?:off |up )?(?:the )?music",
                       r"(?:no more|enough) music"]),
    ("spotify.resume", [r"(?:resume|continue|unpause|un pause|restart|start)(?: the| my)? (?:music|song|track|spotify|playback|podcast|episode|album|playlist)(?: playing)?(?: again)?",
                        r"keep (?:playing|going)|play (?:the )?music(?: again)?|play some music|resume|unpause|un pause|continue(?: playing)?",
                        r"play|music on|turn (?:the )?music (?:back )?on|turn on (?:the )?music|start playing|resume playing|music please",
                        r"spotify (?:play|resume|continue)|(?:put|turn) (?:the )?music back on|back to the music"]),
    ("spotify.next", [r"(?:next|skip)(?: (?:the|this|that))?(?: song| track| one| tune| episode| it)?(?: please)?",
                      r"play (?:the )?next (?:song|track|one|episode)|(?:go to|skip to) the next (?:song|track|one)|next please",
                      r"(?:change|switch) (?:the )?(?:song|track)|(?:a )?different song|another song|spotify (?:next|skip)",
                      r"i (?:do not|dont) like this(?: song)?|not this (?:song|one)|skip this one"]),
    ("spotify.previous", [r"(?:previous|prior|last) (?:song|track|one|tune|episode)|previous",
                          r"play the (?:previous|last|prior) (?:song|track|one|episode)",
                          r"go back (?:a|one) (?:song|track)|back (?:a|one) (?:song|track)|go to the previous (?:song|track)",
                          r"spotify (?:previous|back)"]),
    ("spotify.now", [r"what (?:is )?(?:song )?(?:is )?(?:this|that|playing)(?: song)?(?: called)?",
                     r"what is (?:playing|this song|that song|the song|this track|on|the name of (?:this|that|the) song)(?: now| right now)?",
                     r"what (?:song|track|album|artist|band|podcast|episode) is (?:this|that|playing|on)(?: now| right now)?",
                     r"who (?:sings|sang|is singing|performs|plays|wrote|is playing|made|recorded) (?:this|that|it)(?: song| track| one)?",
                     r"who is (?:this|the artist|the singer|the band|singing|playing)(?: song)?|who is this by|who is it by",
                     r"(?:name|title) (?:of )?(?:this|that) (?:song|track)|what are we listening to|what am i listening to",
                     r"what is the (?:artist|album|band|song)|(?:spotify )?now playing|what is spotify playing"]),
    ("spotify.like", [r"(?:like|save|heart|love|favorite|favourite|bookmark) (?:this|that|the song|the track|this song|this track|that song|it)(?: song| track| one| tune)?",
                      r"(?:save|heart|favorite|favourite) (?:the |this )?(?:song|track)",
                      r"add (?:this|it|the song|this song|that song|this track) to (?:my )?(?:liked songs|likes|favorites|favourites|library|liked|saved songs)",
                      r"i (?:like|love|really like) this(?: song| one| track)?|save (?:it|this) to (?:my )?(?:library|liked songs)"]),
    ("spotify.unlike", [r"(?:unlike|unsave|unheart)(?: this| the| that)?(?: song| track)?",
                        r"remove (?:this|the|that)(?: song| track)? from (?:my )?(?:liked songs|likes|library|favorites)",
                        r"(?:remove|take) (?:this|it|this song) (?:out of|off|from) (?:my )?(?:liked songs|likes|library|favorites)"]),
    ("spotify.shuffle", [r"(?:turn |switch |put )?shuffle (?P<state>on|off)",
                         r"(?:turn|switch) (?P<state>on|off) (?:the )?shuffle",
                         r"(?P<state>stop) shuffling|(?P<state2>no) shuffle|(?:shuffle|mix up|mix) (?P<state3>it|this|the music|the playlist|this playlist|the songs|the album)",
                         r"(?P<state>shuffle)(?: play)?(?: mode)?"]),
    ("spotify.repeat", [r"(?:repeat|loop) (?P<one>this|the|that) (?:song|track|one)|(?:put|play|keep) (?:this|it|the song) on (?:repeat|loop)",
                        r"(?:loop|repeat) (?P<one>it|this)|(?P<one2>on) repeat",
                        r"(?:repeat|loop) (?:the |this )?(?P<all>playlist|album|queue|all)",
                        r"(?:turn |switch )?repeat (?P<state>on|off)|(?:turn|switch) (?P<state2>on|off) repeat|(?P<off>stop) (?:repeating|looping)|no repeat"]),
    ("spotify.queue", [r"(?:add|put) (?P<query>.+?) (?:to|in|on|onto|into) (?:the |my )?(?:spotify )?(?:queue|up next|play queue)",
                       r"(?:queue up|queue) (?P<query>.+)",
                       r"play (?P<query>.+?) (?:next|after this(?: one| song)?)"]),
    ("spotify.transfer", [r"(?:move|switch|transfer|send|cast|shift)(?: the)?(?: music| this| it| spotify| playback| song)? (?:over )?(?:on|to) (?:the |my )?(?P<device>[a-z0-9 ]{2,30}?)(?: speakers?)?",
                          r"play (?:it|this|the music|music|spotify|this song) on (?:the |my )?(?P<device>[a-z0-9 ]{2,30}?)(?: speakers?)?"]),
    ("spotify.play_liked", [r"(?:play|shuffle|put on|start|listen to)(?: me)? (?:my )?(?:liked|saved|favorite|favourite|loved|hearted)(?: songs| tracks| music)?(?: on spotify)?",
                            r"play (?:my )?(?:favorites|favourites|likes)(?: on spotify)?|play (?:my )?(?:spotify )?library|play songs i (?:like|liked|love|saved)|play my (?:own )?music"]),
    ("spotify.play_mine", [r"(?:play|shuffle|put on|start|listen to) (?:my |the )?(?P<name>discover weekly|release radar|daily mix(?: (?:one|two|three|four|five|six|[1-6]))?"
                           r"|on repeat|repeat rewind|time capsule|daylist|day list|wrapped|top songs(?: (?:of|this) (?:the )?year)?|blend)(?: playlist)?(?: on spotify)?",
                           r"(?:play|shuffle|put on|start) my (?P<name>[a-z0-9 ]+?) playlist(?: on spotify)?"]),
    ("spotify.radio", [r"(?:play|start) (?:the )?(?P<seed>.+?) radio(?: station)?(?: on spotify)?",
                       r"(?:play|start) (?:a )?radio (?:station )?(?:for|based on|of|from|like) (?P<seed>.+)",
                       r"(?:play|start)(?: me)? (?:more )?(?:songs|music|stuff|something|more) like (?:this|that)(?: song| one| artist)?(?P<seed>)",
                       r"(?:start )?(?:a )?radio(?: station)? (?:from|for|based on) (?:this|the) song(?P<seed>)|more like this(?P<seed2>)",
                       r"play (?:songs|music|something|stuff) like (?P<seed>.+)"]),
    ("spotify.play_genre", [r"(?:play|put on|start)(?: me| us)? (?:some|something|a little|a bit of|any)(?: more| good| nice)? (?P<mood>.+?)(?: music| songs| tunes| stuff| playlist)?(?: on spotify)?",
                            r"play (?:music|songs|something|a playlist) (?:for|to) (?P<mood>.+?)(?: to)?(?: on spotify)?",
                            r"play (?P<mood>[a-z]+(?: [a-z]+)?) (?:music|playlist|tunes)(?: on spotify)?"]),
    ("spotify.play", [r"(?:play|put on|start playing|listen to|i want to hear|i want to listen to|let us hear|lets hear|let me hear"
                      r"|play me|can i hear|i would like to hear)(?: me)? (?P<query>.+)"]),
    # ---------------------------------------------------------------- dog watcher
    ("dog.alert_cancel", [r"(?:cancel|stop|clear|forget|turn off|remove|delete)(?: the| my| that)? dog (?:alert|alarm|notification|reminder|watch alert)s?",
                          r"never mind (?:the )?dog(?: alert)?|stop (?:telling|alerting) me about (?:the )?dog|(?:no|forget the) dog alert"]),
    ("dog.alert", [r"(?:tell me|let me know|alert me|notify me|warn me|ping me|wake me|wake me up|shout|give me a (?:shout|heads up)|chime|beep)"
                   r" (?:when|if|as soon as|once) " + DOG + r" (?P<event>.+)",
                   r"(?:watch|keep an eye on) " + DOG + r" (?:and|to) (?:tell|let|alert) me(?: know)? (?:when|if) (?:she|he|it|they) (?P<event>.+)",
                   r"(?:set|make) (?:a |an )?dog alert (?:for )?(?:when )?(?:the dog |she |he |it )?(?P<event>.+)"]),
    ("dog.pause", [r"(?:stop|pause|turn off|disable|suspend|quit|switch off|shut off)(?: the)? (?:dog watcher|dog watching|dog watch|watching (?:the )?dog"
                   r"|dog camera|dog cam|dog monitor|dog monitoring|dog detection|dog tracking|dog tracker|camera analysis)",
                   r"dog (?:watcher|watch|watching|cam|camera|monitor) (?:off|pause|paused|stop)",
                   r"stop watching(?: (?:the )?dog)?|privacy mode(?: on)?|(?:turn on|enable) privacy mode|camera privacy(?: on)?"]),
    ("dog.resume", [r"(?:start|resume|turn on|enable|restart|continue|switch on|unpause)(?: the)? (?:dog watcher|dog watching|dog watch|watching (?:the )?dog"
                    r"|dog camera|dog cam|dog monitor|dog monitoring|dog detection|dog tracking|dog tracker|camera analysis)",
                    r"dog (?:watcher|watch|watching|cam|camera|monitor) (?:on|resume|start|back on)",
                    r"(?:watch|keep an eye on|keep watching|start watching|resume watching) " + DOG + r"(?: again)?",
                    r"privacy mode off|(?:turn off|disable|end) privacy mode"]),
    ("dog.person_detection", [r"(?:turn|switch) (?P<state>on|off) (?:the )?person detection",
                              r"(?:turn|switch) (?:the )?person detection (?P<state2>on|off)|person detection (?P<state3>on|off)",
                              r"(?P<state4>enable|disable) person detection"]),
    ("dog.quiet", [r"(?:mute|silence|quiet|pause|turn off|disable|stop) (?:the )?dog (?:alerts|chimes|notifications|alarms)(?P<off>)",
                   r"dog (?:alerts|chimes|notifications) (?P<state>off|on|quiet)",
                   r"(?:unmute|turn on|enable|resume) (?:the )?dog (?:alerts|chimes|notifications|alarms)(?P<on>)"]),
    ("dog.calibrate", [r"(?:calibrate|recalibrate|re calibrate|set up|setup|mark|redo|draw|define)(?: the)? (?:dog )?(?P<region>bed|couch|sofa)(?: region| area| box)?",
                       r"(?:calibrate|recalibrate|set up|setup) (?:the )?(?:dog camera|dog cam|dog watcher|dog watch|camera|regions?)(?P<r2>)",
                       r"(?:dog )?(?P<r3>bed|couch) calibration|calibrate(?: dog watch| the dog watcher| dog watcher)?(?P<r4>)"]),
    ("dog.dark", [r"is (?:it )?too dark (?:for (?:the )?(?:dog )?camera|in (?:the )?dogs? room|in there|to see (?:the )?dog)",
                  r"can (?:the |you )?(?:dog )?camera see(?: anything)?|is (?:the )?(?:dog )?camera (?:working|ok|okay|on|dark|blocked|covered)",
                  r"is (?:the )?dogs? room (?:dark|too dark)|why can not you see " + DOG + r"|(?:can you )?see anything"]),
    ("dog.show", [r"(?:show|let me see|i want to see|pull up|bring up|open|display|put)(?: me)?(?: the)? (?:dog|dog cam|dog camera|dog page|dog screen"
                  r"|dog view|puppy cam|dog watcher|dog watch|dog feed|dog video)(?: on (?:the )?screen)?",
                  r"dog (?:cam|camera|page|screen|feed)|let me see " + DOG + r"|show (?:me )?what " + DOG + r" is doing",
                  r"(?:can i|let me) (?:see|look at|check on) " + DOG + r"(?: on (?:the )?(?:screen|camera))?"]),
    ("dog.snapshot", [r"(?:take|snap|grab|get|save|capture)(?: me)? (?:a |another |one )?(?:picture|photo|pic|snapshot|snap|shot|image|still)(?: of " + DOG + r")?(?: now)?",
                      r"(?:take|snap) (?:the )?dogs? (?:picture|photo|pic)|photograph " + DOG + r"|snap " + DOG + r"|dog (?:picture|photo|snapshot|pic)",
                      r"say cheese"]),
    ("dog.report", [r"(?:dog|dogs) (?:report|summary|update|day|log|recap|diary)(?: for)?(?: today)?|(?:todays|daily) dog (?:report|summary)",
                    r"(?:give me|read me|tell me)(?: the| a)? dog (?:report|summary|update)",
                    r"how (?:was|is|has) " + DOG + r"(?: been)?(?: doing)? today|how was " + DOG + r"s day",
                    r"what (?:did|has) " + DOG + r" (?:do|done|been doing|been up to)(?: today| all day| while i was out)?",
                    r"how much (?:did|has) " + DOG + r" (?:sleep|slept|been sleeping)(?: today)?",
                    r"how long (?:did|has) " + DOG + r" (?:sleep|slept|been sleeping) today"]),
    ("dog.bed_time", [r"how long (?:has|is|was) " + DOG + r" (?:been )?(?:on|in|up on) " + BED,
                      r"how long (?:has )?" + DOG + r" (?:been )?(?:sleeping|asleep|napping|resting|lying down|laying down|lying there|there|on it)(?: for)?",
                      r"how many minutes (?:has )?" + DOG + r" (?:been )?on " + BED + r"|dog bed time"]),
    ("dog.on_bed", [r"is " + DOG + r" (?:on|in|off|up on|still on|still in|lying on|laying on|sleeping on|sleeping in) " + BED,
                    r"is " + DOG + r" in bed|(?:has|did) " + DOG + r" (?:get|got|gotten|go|gone|jump|jumped) (?:on|in|into|up on|onto|off) " + BED,
                    r"is (?:anyone|anything|the dog) on " + BED]),
    ("dog.last_move", [r"when (?:did|was) " + DOG + r" (?:last )?(?:move|moved|get up|got up|wake up|woke up|stir|leave|left|come in|show up|seen|moving|active|here|on camera)(?: last)?",
                       r"(?:has|did) " + DOG + r" (?:move|moved|been moving|get up|got up|gotten up|woken up|wake up)(?: yet| recently| lately| at all)?",
                       r"last time " + DOG + r" (?:moved|was seen|was here|got up)|when was the last time " + DOG + r" (?:moved|was seen|got up)"]),
    ("dog.activity", [r"what is " + DOG + r" (?:doing|up to)(?: right now| now)?",
                      r"is " + DOG + r" (?:still )?(?:moving|awake|up|active|playing|walking|asleep|sleeping|napping|resting|lying down|laying down|ok|okay|alright|all right)",
                      r"how is " + DOG + r"(?: doing)?|check on " + DOG + r"|dog (?:status|activity)"]),
    ("dog.person", [r"is (?:there )?(?:anyone|anybody|someone|somebody|a person|a stranger|an intruder|any people) (?:in|near|by|with) (?:the |her |his |its |that )?"
                    r"(?:dogs? room|room|camera|view|picture|dog)(?: right now| now)?",
                    r"(?:does|do|can) (?:the |you )?(?:dog )?camera see (?:anyone|anybody|someone|a person|people)",
                    r"is (?:the )?(?:dogs? )?room empty|who is (?:in the room|with the dog|on (?:the )?camera)|is anyone in there"]),
    ("dog.where", [r"where (?:is|are) " + DOG + r"s?(?: right now| now| at)?",
                   r"(?:(?:can|do) you )?see " + DOG + r"|(?:find|locate|spot) " + DOG + r"|where did " + DOG + r" go",
                   r"is " + DOG + r" (?:there|here|home|in the room|in (?:her|his|its|the) room|in view|around|visible|on camera|in the picture|in sight)",
                   r"dog location|which room is " + DOG + r" in|what room is " + DOG + r" in|is " + DOG + r" in (?:her|his|its|the) (?:room|crate)"]),
    # ---------------------------------------------------------------- agenda (shared Google calendar via HA; echo_calendar.py)
    # Last before Claude so every older intent wins. agenda.when with no matching event falls through to HA / Claude.
    ("agenda.show", [r"(?:show|open|pull up|bring up|display|put up|let me see)(?: me)? " + CAL + r"(?: on (?:the )?screen)?(?: for (?:this |the )?week)?",
                     r"(?:family )?calendar(?: page| screen)?"]),
    ("agenda.week", [r"what is (?:on )?" + CAL + r" (?:for |on )?this week|what is (?:on |happening |going on )?this week",
                     r"what (?:do|have) (?:i|we) (?:got |have |get )?(?:going on |on |planned |scheduled )?(?:for )?this week",
                     r"what (?:does|is) (?:my |the |our )?week (?:look|looking)(?: like)?|" + CAL + r" for (?:this |the )?week"]),
    ("agenda.next", [r"what is (?:my |the |our )?next (?:event|appointment|meeting|thing)(?: on " + CAL + r")?",
                     r"what is (?:up )?next on " + CAL + r"|what is coming up(?: on " + CAL + r")|whats coming up on " + CAL,
                     r"when is (?:my |the |our )?next (?:event|appointment|meeting)|(?:my )?next (?:event|appointment|meeting)"]),
    ("agenda.day", [r"what (?:is|does) (?:my |the |our )?(?:day|schedule|agenda|calendar)(?: look| looking)?(?: like)?(?: (?:for )?(?P<day>today|tomorrow))?",
                    r"what (?:is|does) (?P<day>today|tomorrow) (?:look|looking)(?: like)?",
                    r"(?:what is|is there anything|anything) on " + CAL + r"(?: (?:for )?(?P<day>today|tomorrow|" + WDAYS + r"))?",
                    r"(?:what is|is there anything|anything) on (?:for )?(?P<day>today|tomorrow|" + WDAYS + r")(?: on " + CAL + r")?",
                    r"what (?:do|have) (?:i|we) (?:got |have |get )?(?:going on |on |planned |scheduled )?(?:for )?(?P<day>today|tomorrow|" + WDAYS + r")",
                    r"(?:read |tell |give )?(?:me )?(?P<day>today|tomorrow)s (?:agenda|schedule|calendar)",
                    r"(?:read|tell|give) me " + CAL + r"(?: for (?P<day>today|tomorrow))?|" + CAL + r" for (?P<day2>today|tomorrow)"]),
    ("agenda.when", [r"when is (?:the |my |our )?(?!it\b|sunset\b|sunrise\b)(?P<title>.+?)(?: on " + CAL + r")?",
                     r"what (?:day|time) is (?:the |my |our )?(?!it\b|sunset\b|sunrise\b)(?P<title>.+?)(?: on " + CAL + r")?"]),
    # ---------------------------------------------------------------- Claude catch-all (last)
    ("claude.ask", []),   # decided in match(): "claude <anything>" / "ask claude <anything>"
]

COMPILED = [(name, [_c(p) for p in pats]) for name, pats in INTENTS]
INTENT_NAMES = [n for n, _ in INTENTS]
CONTEXTUAL = {"confirm.yes", "confirm.no", "bare.stop", "bare.cancel"}

CLAUDE_ASK_RE = re.compile(r"^(?:(?:hey|ok|okay|so|um|ask|tell|yo) )*claude (?:to )?(?P<text>.+)$")
ORIG_PREFIX_RE = re.compile(r"^\W*(?:(?:hey|ok|okay|so|um|ask|tell|yo)[\s,]+)*(?:"
                            + "|".join(re.escape(a) for a in CLAUDE_ALIASES)
                            + r")\b[\s,.!?:;-]*(?:to\b\s*)?", re.I)


# ------------------------------------------------------------------ arguments
def parse_number(s: str | None):
    """'thirty five' -> 35, '12' -> 12, 'a' -> 1, None/'' -> None."""
    if not s:
        return None
    s = s.strip()
    if s.isdigit():
        return int(s)
    if s in ("half a", "half an"):
        return 0.5
    m = re.fullmatch(r"(?:(?P<h>\w+) )?hundred(?: (?:and )?(?P<rest>.+))?", s)
    if m:
        h, rest = parse_number(m["h"] or "one"), parse_number(m["rest"] or "zero")
        return h * 100 + rest if h is not None and rest is not None and 1 <= h <= 9 and rest < 100 else None
    vals = [NUM_WORDS[w] if w in NUM_WORDS else int(w) if w.isdigit() else None for w in s.split()]
    if None in vals or not 1 <= len(vals) <= 2:
        return None
    if len(vals) == 2 and not (vals[0] in (0, *range(20, 100, 10)) and 1 <= vals[1] <= 9):
        return None               # "thirty five" and "oh five" are one number; "one thirty" is not
    return sum(vals)


def parse_duration(s: str):
    """'30 minutes' -> 1800, 'half an hour' -> 1800, 'an hour and a half' -> 5400, '45' -> 2700,
    'after this song' -> 'end_of_track'; None when not a duration."""
    t = normalize(s)
    if re.search(r"\b(?:after|end of) (?:this|the) (?:song|track|episode)\b", t) or re.fullmatch(r"(?:this|the|the current) (?:song|track|episode)(?: ends| is over| is done)?", t):
        return "end_of_track"
    if re.fullmatch(r"(?:in )?(?:half an hour|a half hour|half hour|thirty minutes)", t):
        return 1800
    m = re.fullmatch(r"(?:in |for )?(?:an|one|a) hour and a half", t)
    if m:
        return 5400
    m = re.fullmatch(r"(?:in |for )?(?:another |the next |only )?(?P<n>[a-z0-9 ]+?) (?:more )?(?P<u>hours?|hrs?|minutes?|mins?|seconds?|secs?)"
                     r"(?: and (?:a )?half)?(?: from now)?", t)
    if m:
        n = parse_number(m.group("n"))
        if n is None:
            return parse_timer_duration(t)      # "1 hour 30 minutes", "1 and a half hours"
        if t.endswith("and a half") or t.endswith("and half"):
            n += 0.5
        u = m.group("u")
        mult = 3600 if u.startswith("h") else 60 if u.startswith("m") else 1
        return int(n * mult)
    n = parse_number(t)
    if n is not None and 0 < n <= 180:
        return int(n * 60)        # a bare number is minutes
    return None


_DUR_UNIT_RE = r"\b(?:hours?|hrs?|minutes?|mins?|seconds?|secs?)\b"
_DUR_UNIT = r"(?P<u>hours?|hrs?|minutes?|mins?|seconds?|secs?)"


def _open_clock(s: str) -> str:
    """'1:30' -> '1 minutes 30 seconds': the length of a timer, not a time of day ('1:30 pm' stays)."""
    return re.sub(r"\b(\d+)\s*:\s*(\d{2})\b(?!\s*[ap]\.?m\b)", lambda m: f"{m[1]} minutes {int(m[2])} seconds", s, flags=re.I)


def parse_timer_duration(s: str):
    """Timer length in seconds, or None. Understands 'ten minutes', '90 seconds', 'an hour and a half',
    '1 hour 15 minutes', 'two and a half minutes', 'half an hour', 'ten minute' and a bare number
    (minutes). Longer than 24 h or zero is None. parse_duration() (sleep timer) does the simple cases."""
    t = normalize(_open_clock(s or ""))
    t = re.sub(r"^(?:for |of |in |another |the next |only |about |around |like |just )+", "", t)
    t = re.sub(r"(?: from now| more| please)+$", "", t).strip()
    if not t:
        return None
    if re.fullmatch(r"(?:an? )?(?:half an hour|half hour|half a hour)", t):
        return 1800
    if re.fullmatch(r"(?:an? |one )?hour and (?:a )?half", t):
        return 5400
    if re.fullmatch(r"(?:an? |one )?(?:quarter of an hour|quarter hour|quarter of a hour)", t):
        return 900
    # "<n> and a half <unit>" and "<n> <unit> and a half"
    m = re.fullmatch(r"(?P<n>[a-z0-9 ]+?) and (?:a )?half " + _DUR_UNIT, t)
    if m:
        n = parse_number(m.group("n"))
        if n is None or m.group("n") in ("a", "an"):
            return None
        mult = 3600 if m.group("u").startswith("h") else 60 if m.group("u").startswith("m") else 1
        return _dur_ok(int((n + 0.5) * mult))
    if not re.search(_DUR_UNIT_RE, t):          # a bare number is minutes
        n = parse_number(t)
        return _dur_ok(int(n * 60)) if n is not None and 0 < n <= 180 else None
    total, pos, found = 0.0, 0, False
    pat = re.compile(r"\s*(?:and\s+)?(?:(?P<half>half an?)|(?P<n>[a-z0-9]+(?: hundred(?: (?:and )?[a-z0-9]+)?)?(?: [a-z]+)?)) " + _DUR_UNIT + r"(?: and (?:a )?half)?")
    while pos < len(t):
        m = pat.match(t, pos)
        if not m:
            return None
        u = m.group("u")
        mult = 3600 if u.startswith("h") else 60 if u.startswith("m") else 1
        if m.group("half"):
            n = 0.5
        else:
            n = parse_number(m.group("n"))
            if n is None:        # "twenty five" read as one number; "one hour" may have eaten the unit word
                return None
        if m.group(0).endswith("half") and not m.group("half"):
            n += 0.5
        total += n * mult
        pos, found = m.end(), True
    if not found:
        n = parse_number(t)
        if n is not None and 0 < n <= 180:
            total, found = n * 60, True
    return _dur_ok(int(total)) if found else None


def _dur_ok(sec: int):
    return sec if 0 < sec <= 24 * 3600 else None


def parse_session_ref(groups: dict) -> dict | None:
    """From a SESS match: {'index': 2} | {'index': -1} (last) | {'name': 'ff'} | None."""
    ref, ordw = groups.get("ref"), groups.get("ord")
    if ordw:
        return {"index": ORDINALS[ordw]}
    if not ref:
        return None
    toks = ref.split()
    if len(toks) == 1 and (toks[0] in NUM_WORDS or toks[0].isdigit()) and toks[0] not in ("a", "an"):
        n = parse_number(toks[0])
        if n is not None and n < 10:
            return {"index": n}
    out = ""
    for tk in toks:
        if tk in LETTERS:
            out += LETTERS[tk]
        elif tk in NUM_WORDS and tk not in ("a", "an"):
            out += str(NUM_WORDS[tk])
        elif re.fullmatch(r"[0-9a-f]{1,3}", tk):
            out += tk
        elif tk.endswith("s") and re.fullmatch(r"[0-9a-f]{1,3}", tk[:-1]):
            out += tk[:-1]          # "nova ffs last answer"
        else:
            return None
    return {"name": out} if out else None


def resolve_session(ref: dict | None, names: list[str]) -> str | None:
    """Session ref -> one of `names` (as `claude agents --json` orders them; the dashboard shows
    the same order). Index is 1-based; -1 is the last. A name hint matches the end of a name
    ('ff' -> 'nova-ff'), then a close match. None when nothing fits or it is ambiguous."""
    if not ref or not names:
        return None
    if "index" in ref:
        i = ref["index"]
        if i == -1:
            return names[-1]
        return names[i - 1] if 1 <= i <= len(names) else None
    hint = ref["name"]
    ends = [n for n in names if re.split(r"[-_ ]", n.lower())[-1] == hint]
    if len(ends) == 1:
        return ends[0]
    if len(hint) < 2:
        return None             # one letter ("f") is never enough to pick nova-ff over nova-f4
    exact = [n for n in names if n.lower().replace("-", "").endswith(hint)]
    if len(exact) == 1:
        return exact[0]
    tails = {re.split(r"[-_ ]", n.lower())[-1]: n for n in names}
    close = difflib.get_close_matches(hint, list(tails), n=2, cutoff=0.5)
    return tails[close[0]] if len(close) == 1 else None


SHUFFLE_ON = {"on", "shuffle", "it", "this", "the music", "the playlist", "this playlist", "the songs", "the album"}
ALERT_EVENTS = [
    ("bed_off", r"(?:leaves?|gets? off|gets? up (?:from|off)|jumps? off|is off|comes? off|is not on) " + BED + r"|(?:leaves?|gets? off|gets? out of) (?:her |his |its )?bed"),
    ("bed_on", r"(?:gets? (?:on|in|into|onto|up on)|goes? (?:to|on)|jumps? (?:on|onto|up on)|is (?:on|in)|lies down on|lays down on) " + BED),
    ("furniture", r"(?:gets? on|jumps? on|is on|goes? on) (?:the )?(?:couch|sofa|chair|furniture)"),
    ("gone", r"leaves? (?:the |her |his |its )?room|goes? out|disappears?|is gone|is out of (?:view|sight)|leaves?$"),
    ("seen", r"comes? (?:back|in|home)|returns?|is back|shows? up|appears?|is (?:in view|visible)"),
    ("moves", r"wakes? up|moves?|gets? up|stirs?|starts? moving|is (?:awake|up|moving)"),
    ("rests", r"(?:falls? asleep|lies down|lays down|goes? to sleep|settles(?: down)?|calms? down|is asleep|stops? moving)"),
]


def _args(intent: str, gd: dict, s: str) -> dict:
    gd = {k: v for k, v in gd.items() if v is not None}
    a: dict = {}
    if "ref" in gd or "ord" in gd:
        ref = parse_session_ref(gd)
        if ref:
            a["session"] = ref
    if intent == "claude.tell":
        a["text"] = gd.get("text", "")
    elif intent in ("volume.set",):
        lv = gd.get("level", "")
        if lv in ("", "max", "maximum", "full"):
            a["level"] = "max"
        else:
            n = parse_number(lv)
            a["level"] = int(n) if n is not None else None
    elif intent == "spotify.seek":
        verb, d = gd.get("verb", ""), gd.get("dir", "")
        back = verb in ("rewind", "back up", "skip back", "jump back", "go back a bit", "back a bit") or d.startswith("back")
        n = parse_number(gd.get("n")) if gd.get("n") else 30
        unit = gd.get("unit", "s")
        secs = int((n or 30) * (60 if unit.startswith("m") else 1))
        a["seconds"] = -secs if back else secs
    elif intent == "spotify.sleep_timer":
        a["seconds"] = parse_duration(gd.get("dur", ""))
    elif intent.startswith("timer."):
        nm = (gd.get("name") or gd.get("name2") or gd.get("name3") or "").strip()
        if nm:
            a["name"] = nm
        if "dur" in gd:
            a["seconds"] = parse_timer_duration(gd["dur"])
    elif intent == "spotify.shuffle":
        st = gd.get("state") or gd.get("state2") or gd.get("state3")
        a["state"] = st in SHUFFLE_ON if st else True
        if gd.get("state2") == "no" or st in ("off", "stop"):
            a["state"] = False
    elif intent == "spotify.repeat":
        if gd.get("off") or (gd.get("state") or gd.get("state2")) == "off" or s.startswith("no repeat"):
            a["state"] = "off"
        elif gd.get("all"):
            a["state"] = "context"
        else:
            a["state"] = "track"
    elif intent in ("spotify.play", "spotify.queue"):
        a.update(parse_play_query(gd.get("query", "")))
    elif intent == "spotify.play_genre":
        a["mood"] = gd.get("mood", "").strip()
    elif intent == "spotify.play_mine":
        a["name"] = gd.get("name", "").strip()
    elif intent == "spotify.play_liked":
        a["shuffle"] = s.startswith("shuffle")
    elif intent == "spotify.radio":
        a["seed"] = (gd.get("seed") or "").strip() or "current"
    elif intent == "spotify.transfer":
        a["device"] = gd.get("device", "").strip()
    elif intent == "dog.alert":
        ev = gd.get("event", "").strip()
        a["event"] = next((name for name, p in ALERT_EVENTS if re.search(r"^(?:" + p + r")", ev)), None)
        a["raw"] = ev
    elif intent == "dog.person_detection":
        st = gd.get("state") or gd.get("state2") or gd.get("state3") or gd.get("state4")
        a["state"] = st in ("on", "enable")
    elif intent == "dog.quiet":
        if "on" in gd or gd.get("state") == "on":
            a["quiet"] = False
        else:
            a["quiet"] = True
    elif intent == "dog.calibrate":
        r = gd.get("region") or gd.get("r3") or "bed"
        a["region"] = "couch" if r in ("couch", "sofa") else "bed"
    elif intent == "agenda.day":
        a["day"] = gd.get("day") or gd.get("day2") or "today"
    elif intent == "agenda.when":
        a["title"] = gd.get("title", "").strip()
    return a


KIND_WORDS = {"playlist": "playlist", "album": "album", "artist": "artist", "song": "track", "track": "track",
              "podcast": "show", "show": "show", "episode": "episode", "audiobook": "audiobook"}


def parse_play_query(q: str) -> dict:
    """'the album abbey road' -> {'query': 'abbey road', 'kind': 'album'};
    'hey jude by the beatles' -> {'query': 'hey jude', 'artist': 'the beatles', 'kind': 'track'}."""
    t = re.sub(r"\s+(?:on|from|in) spotify$", "", q.strip())
    t = re.sub(r"^(?:the |a |some )?(?:song|track) called ", "song ", t)
    kind = None
    m = re.match(r"^(?:the |a |an |my )?(playlist|album|artist|song|track|podcast|show|episode|audiobook)(?: called| named)? (.+)$", t)
    if m:
        kind, t = KIND_WORDS[m.group(1)], m.group(2)
    else:
        m = re.match(r"^(?:the )?(.+?) (playlist|album|podcast|audiobook)$", t)
        if m:
            kind, t = KIND_WORDS[m.group(2)], m.group(1)
    out = {"query": t, "kind": kind}
    m = re.match(r"^(.+?) by (.+)$", t)
    if m and kind in (None, "track", "album"):
        out.update(query=m.group(1), artist=m.group(2), kind=kind or "track")
    return out


# ------------------------------------------------------------------ the matcher
def match(transcript: str, ctx: dict | None = None):
    """-> (intent, args) or (None, {}) when the phrase belongs to Home Assistant / nobody."""
    ctx = ctx or {}
    if re.search(r"\btimer\b", transcript or "", re.I):
        transcript = _open_clock(transcript)        # before the colon is dropped
    s = strip_fillers(canonical(transcript))
    if not s:
        return None, {}
    for name, pats in COMPILED:
        for p in pats:
            m = p.fullmatch(s)
            if not m:
                continue
            if name in CONTEXTUAL:
                return _contextual(name, ctx, s)
            if name == "spotify.transfer" and m.group("device") in ("spotify", "echo", "the echo", "here", "this"):
                return "spotify.resume", {}
            return name, _args(name, m.groupdict(), s)
    m = CLAUDE_ASK_RE.match(s)
    if m and not re.match(r"^(?:ask|tell) ", s):
        # "Claude, play some jazz" / "Claude, is the dog on the bed": a command addressed to
        # Claude still runs; "ask Claude ..." / "tell Claude ..." always go to Claude.
        it, args = match(m.group("text"), ctx) if not m.group("text").startswith("claude") else (None, {})
        if it and it != "claude.ask":
            return it, args
    if m:
        om = ORIG_PREFIX_RE.match(WAKE_RE.sub("", transcript.strip()))
        text = WAKE_RE.sub("", transcript.strip())[om.end():].strip(" ,.!?") if om else m.group("text")
        return "claude.ask", {"text": text or m.group("text")}
    return None, {}


def _contextual(name: str, ctx: dict, s: str):
    pending = ctx.get("pending_confirm")
    if name == "confirm.yes":
        return ("confirm.yes", {}) if pending else (("timer.ack", {}) if ctx.get("timer_alert") else (None, {}))
    if name == "confirm.no":
        return ("confirm.no", {}) if pending else (("timer.ack", {}) if ctx.get("timer_alert") else (None, {}))
    # bare.stop / bare.cancel: the most recent, most specific thing is stopped
    if pending:
        return "confirm.no", {}
    if ctx.get("timer_alert"):         # a timer is ringing: "stop" / "cancel" / "okay" silences it
        return "timer.ack", {}
    if ctx.get("claude_inflight"):
        return "claude.cancel", {}
    if name == "bare.cancel" and ctx.get("sleep_timer"):
        return "spotify.sleep_cancel", {}
    if name == "bare.stop" and ctx.get("music_playing"):
        return "spotify.pause", {}
    return None, {}          # HA: timers, alarms, its own "stop"/"cancel"/"never mind"


# ------------------------------------------------------------------ safety helpers
DESTRUCTIVE_RE = re.compile(
    r"\b(?:delete|deleting|remove|rm|rmdir|wipe|erase|purge|drop|truncate|destroy|overwrite|force|--force|reset"
    r"|revert|rebase|push|merge|deploy|publish|release|flash|format|sudo|root|chmod|chown|kill|shutdown|reboot|restart"
    r"|uninstall|install|download|pay|payment|buy|sell|order|transfer|withdraw|money"
    r"|credential|password|secret|token|key|ssh|firewall|disable|unlock|permission|approve all|bypass|skip permissions)\b", re.I)


def is_destructive(text: str) -> bool:
    """True when a question or an instruction mentions anything that could lose data, spend
    money, change the machine or open access. Voice never approves such a thing: the reply is
    "That one needs you at the keyboard." Deny/'no' is always allowed."""
    return bool(DESTRUCTIVE_RE.search(text or ""))


VOLUME_STEP = 2      # same as the HA automation voice_echo_volume
VOLUME_FLOOR = 1
VOLUME_MAX_RAISE = 4  # one spoken "set" may raise the level by at most this much (a misheard
                      # "fifty" or "fifteen" can not blast the room); lowering has no limit


def volume_target(intent: str, args: dict, current: int, cap: int, max_raise: int = VOLUME_MAX_RAISE):
    """New Echo media volume for a volume.* intent.
    Never above `cap`; never raised when the level is already at or over the cap; 'max' is one
    step; a 'set' raises at most `max_raise`. -> (target, limited) where limited is True when the
    cap or the raise limit stopped it short of what was asked. The listener sends HA
    'set volume to <target>', so the HA automation's own clamp (1..15 today) still applies."""
    cap, current = int(cap), int(current)
    if intent == "volume.down":
        return max(current - VOLUME_STEP, VOLUME_FLOOR), False
    if intent == "volume.up" or (intent == "volume.set" and args.get("level") in ("max", None)):
        if current >= cap:
            return current, True
        t = min(current + VOLUME_STEP, cap)
        return t, t >= cap
    if intent == "volume.set":
        want = max(int(args["level"]), VOLUME_FLOOR)
        if want <= current:
            return want, False                   # lowering (or same) always works
        if current >= cap:
            return current, True
        t = min(want, cap, current + max_raise)
        return t, t < want
    raise ValueError(intent)


# ------------------------------------------------------------------ spoken replies (pure)
def speak_session(name: str) -> str:
    """'nova-ff' -> 'nova F F', 'nova-7c' -> 'nova 7 C' (Kokoro reads 'ff' as a word)."""
    parts = re.split(r"[-_]", name or "")
    if len(parts) >= 2 and re.fullmatch(r"[0-9a-z]{1,3}", parts[-1]):
        parts[-1] = " ".join(parts[-1].upper())
    return " ".join(parts)


def _list(items):
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


NUMBER_NAMES = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]


def _count(n, word):
    w = NUMBER_NAMES[n] if 0 <= n < len(NUMBER_NAMES) else str(n)
    return f"{w} {word}{'' if n == 1 else 's'}"


def sessions_reply(sessions: list) -> str:
    """`claude agents --json` rows -> 'Six sessions. Busy: nova F F and nova F 4. The rest are idle.'"""
    if not sessions:
        return "No Claude sessions are running."
    busy = [speak_session(x.get("name", "")) for x in sessions if x.get("status") == "busy"]
    head = _count(len(sessions), "session").capitalize() + "."
    if not busy:
        return head + " All idle."
    if len(busy) == len(sessions):
        return head + " All busy."
    return f"{head} Busy: {_list(busy)}. The rest are idle."


REASON_WORDS = {"ask": "has a question", "question": "asked you something", "approval": "is waiting for approval"}


def attention_reply(attn) -> str:
    """Bridge attention (a list of names, or {name: 'ask'|'question'|'approval'}) -> a sentence."""
    if not attn:
        return "Nothing needs you right now."
    if isinstance(attn, dict):
        parts = [f"{speak_session(n)} {REASON_WORDS.get(r, 'needs you')}" for n, r in sorted(attn.items())]
    else:
        parts = [f"{speak_session(n)} needs you" for n in sorted(attn)]
    s = _list(parts)
    return s[0].upper() + s[1:] + "."


DOG_NAME = os.environ.get("VOICE_DOG_NAME", "").strip()        # e.g. "Biscuit"; else "the dog"
# detection not answering: say where the camera is.
DOG_OFF_REPLY = "Dog detection is off. The live dog camera is on the phone remote."
ACTIVITY_WORDS = {"lying": "lying down", "moving": "moving around", "active": "up and active",
                  "absent": "not in view", "paused": "not watched"}


def _when(iso_s, now):
    """ISO time -> ('2:14 am', '20 minutes ago') in local time; (None, None) when missing."""
    import datetime as _dt
    if not iso_s:
        return None, None
    try:
        t = _dt.datetime.fromisoformat(str(iso_s).replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None, None
    clock = t.strftime("%I:%M %p").lstrip("0").lower()
    mins = int(max(0, now - t.timestamp()) // 60)
    if mins < 1:
        ago = "just now"
    elif mins < 90:
        ago = f"{mins} minute{'s' if mins != 1 else ''} ago"
    else:
        h = round(mins / 60)
        ago = f"about {h} hour{'s' if h != 1 else ''} ago"
    return clock, ago


def _mins(m):
    m = int(m or 0)
    if m < 60:
        return f"{m} minute{'s' if m != 1 else ''}"
    h, r = divmod(m, 60)
    return f"{h} hour{'s' if h != 1 else ''}" + (f" {r} minute{'s' if r != 1 else ''}" if r else "")


def dog_reply(intent: str, st: dict | None, now: float) -> str:
    """dogwatch GET /status (127.0.0.1:5180) -> the spoken answer for a read-only dog.* intent."""
    name = DOG_NAME or "the dog"
    Name = name[0].upper() + name[1:]
    if not st:
        return DOG_OFF_REPLY
    if st.get("paused"):
        return "Dog watching is paused. Say: watch the dog, to turn it back on."
    if not st.get("camera_ok"):
        return "The camera is not sending pictures right now."
    s = st.get("state") or {}
    bed = st.get("bed") or {}
    seen_clock, seen_ago = _when(s.get("last_seen"), now)
    seen = f" {Name} was last seen at {seen_clock}, {seen_ago}." if seen_clock else ""
    if intent == "dog.dark":
        if st.get("dark"):
            return "Yes, it is too dark in there to see." + (f" Brightness {st.get('luma')} out of 255." if st.get("luma") is not None else "")
        return "The camera can see fine." + (f" Brightness {st.get('luma')} out of 255." if st.get("luma") is not None else "")
    if intent == "dog.person":
        if not st.get("person_detection"):
            return "Person detection is off, so I can not tell."
        if st.get("dark"):
            return "It is too dark in there to tell."
        return "Yes, someone is in view." if s.get("person") else "No one is in view."
    if st.get("dark"):
        return "It is too dark in there to see." + seen
    act = s.get("activity", "absent")
    region = s.get("region")
    has_bed = "bed" in (st.get("regions") or {})
    if intent in ("dog.on_bed", "dog.bed_time") and not has_bed:
        return "The bed is not marked yet. Say: calibrate the bed."
    if intent == "dog.on_bed":
        if bed.get("on"):
            return f"Yes, {name} has been on the bed for {_mins(bed.get('minutes'))}."
        if s.get("dog_visible"):
            return f"No. {Name} is in view but not on the bed."
        return f"No. I do not see {name}." + seen
    if intent == "dog.bed_time":
        if bed.get("on"):
            since, _ = _when(bed.get("since"), now)
            return f"About {_mins(bed.get('minutes'))}" + (f", since {since}." if since else ".")
        left = next((e for e in reversed(st.get("timeline") or [])
                     if e.get("field") == "region" and e.get("old") == "bed"), None)
        lc, la = _when(left and left.get("t"), now)
        return f"{Name} is not on the bed now." + (f" {Name} left it at {lc}, {la}." if lc else "")
    if intent == "dog.where":
        if not s.get("dog_visible"):
            return f"I do not see {name}." + (seen if seen else f" I have not seen {name} yet.")
        place = "on the bed" if region == "bed" else (f"on the {region}" if region not in (None, "", "none", "elsewhere") else "in view")
        doing = ACTIVITY_WORDS.get(act, act)
        return f"{Name} is {place}" + (f", {doing}." if doing else ".")      # the Reolink knows "in view", not what the dog is doing
    if intent == "dog.activity":
        if not s.get("dog_visible") or act == "absent":
            return f"I do not see {name}." + seen
        since_c, since_a = _when((s.get("since") or {}).get("activity"), now)
        tail = f", since {since_c}." if since_c else "."
        return f"{Name} is {ACTIVITY_WORDS.get(act, act)}{tail}"
    if intent == "dog.last_move":
        if s.get("dog_visible") and act in ("moving", "active"):
            return f"{Name} is moving right now."
        mv = next((e for e in reversed(st.get("timeline") or [])
                   if e.get("field") == "activity" and (e.get("old") in ("moving", "active") or e.get("new") in ("moving", "active"))), None)
        mc, ma = _when(mv and mv.get("t"), now)
        if mc:
            return f"{Name} last moved at {mc}, {ma}."
        return (f"I have not seen {name} move recently." + seen) if seen else f"I have not seen {name} move yet."
    raise ValueError(intent)


if __name__ == "__main__":
    import json
    import sys
    for line in (sys.argv[1:] or sys.stdin.read().splitlines()):
        print(json.dumps({"text": line, "match": match(line)}))
