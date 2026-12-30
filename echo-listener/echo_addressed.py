"""Was it said to the assistant? Two signs, put together: how strongly the model leaned towards `ignore` when it chose a tool, and how the
sentence is worded. Neither is good enough alone. Small models take "he plays guitar in some band downtown" for a request to play it, but they
are often unsure about it, and the server reports that with the choice itself: no second question, no extra time.

  lean()     the probability the model gave to `ignore`, from a chat completion that was asked for logprobs. None = the server did not say.
  remark()   a score: the higher, the more likely people are talking to each other. The limits below lean towards doing what was said: a request
             that is ignored annoys more than a remark that is answered.

The weights and limits were chosen with both models on about 3,100 lines (made up here, and from public collections of voice commands and of
conversations) and scored on 970 others. docs/local-model.md has the numbers, tests/talk/measure.py measures again. Standard library only, no state.
"""
import math
import re

IGNORE_ABOVE = 2.4        # a score over this: stay silent, whatever the model chose
ASK_BELOW = 0.8           # the model chose `ignore`, but the score is under this: ask it once more
SURE = 0.003              # nothing counts as more certain than this: the larger model is just as sure of its mistakes

_POLITE = (r"(?:(?:please|now|okay|ok|hey|and|then|actually|just|no|also)\s+)*"
           r"(?:(?:can|could|would|will) you (?:please |also |just )?|i (?:want|need|would like|'d like) (?:you )?to |i'd like (?:you )?to |go ahead and )?(?:please )?")
_COMMAND = re.compile(
    _POLITE + r"(?:turn (?:on|off|up|down|it|the|that|this|my|all)|switch (?:on|off|the|to)|set|play|pause|resume|stop|skip|next|previous|add|remind me|cancel|delete|remove|clear|"
    r"open|show me|start|mute|unmute|volume|louder|quieter|softer|read (?:me|my|the|it|that)|tell me (?:a|an|about|all|any|anything|everything|what|when|how|if|the|more|something|who|where|why)|look up|search|find me|"
    r"give me (?:a|an|the|some|directions|instructions|updates)|dim|brighten|shuffle|repeat|say that again|snooze|wake me|convert|define|explain|schedule|create|make (?:a|an|it|the|me)|"
    r"put .+ (?:on|to) (?:the|my) .*list|put on some|lights? (?:on|off)|timer|good (?:night|morning)|go (?:home|back)|help$|check|list|update|let me know (?:when|if|in|about)|send (?:a|an|the|me)|read|let's (?:play|listen)|(?:don't|do not|stop) (?:speak|talk|play|remind)(?:ing)?|find out|describe|calculate|"
    r"how about)\b", re.I)
_QUESTION = re.compile(
    r"(?:(?:and|so|okay|hey|please)\s+)?(?:what(?:'s|s| is| are| was| time| day| does| do i| can i| else| about)?|who(?:'s| is| was| won| sings| wrote)?|when(?:'s| is| does| was| do)?|"
    r"where(?:'s| is| was)?|how (?:many|much|long|far|old|tall|hot|cold|big|do i|do you spell|do you say|is|does|about)|why (?:is|does|do|are)|is (?:it|there|the)|are there|"
    r"will (?:it|there|i need)|do i|does|did|was|were|has|should i|which|are (?!you\b|we\b|they\b|these\b|those\b)|can (?!you\b)|how did|"
    r"(?:the |give (?:me )?(?:the |a )?|find )?(?:meaning|definition|details|difference)|do you (?:have (?:a|an|any)|know (?:a|any|how|what|when|where|who|why)|recommend))\b", re.I)
_FOLLOW_UP = re.compile(r"(?:and|also|plus|what about|how about)\s+(?!(?:then|that|that's|this|so|i|i'm|you|we|he|she|they|it|it's)\b)\S+(?:\s+\S+){0,3}$", re.I)       # and on Friday

_YOU = re.compile(r"\b(?:you|your|yours|you're|you've|you'll|you'd|yourself)\b", re.I)
_YOU_ASSISTANT = re.compile(_POLITE + r"(?:can|could|would|will) you\b|(?:thank you|thanks|do you know|can you|how (?:do|would|should) you|what can you|let me know|would you recommend|who are you|are you able|what do you think|tell me|do you (?:have (?:a|an|any)|recommend)|"
                            r"how (?:long |much |many \w+ |hot )?(?:do|should|would) you (?:cook|boil|bake|roast|grill|fry|steam|make|spell|say|pronounce|clean|get rid|convert))", re.I)
_OTHERS = re.compile(r"\b(?:he|she|him|her|his|hers|he's|she's|he'll|she'll|we|we're|we'll|we've|us|our|let's|mom|dad|honey|sweetie|sir|folks)\b", re.I)
_THEM = re.compile(r"\b(?:they|they're|them|their)\b", re.I)          # also what a question is about: is it safe to eat them raw
_MYSELF = re.compile(r"\b(?:i'm|i was|i've|i had|i did|i think|i thought|i know|i don't|i guess|i just|i told|i said|i got|i can't|i love|i hate|i'll|i wish|i mean|i have|i already|me too|"
                     r"my (?:boss|wife|husband|mom|dad|sister|brother|son|daughter|kids|friend|job|name))\b", re.I)
_REPLY = re.compile(r"(?:yeah|yes|yep|no|nope|oh|well|uh|um|right|sure|okay so|so|but|because|and then|really|hey|hello|hi|wow|sorry|excuse me|here|there|that's|that is|it's|it is|it was|"
                    r"this is|these|those|you|he|she|they|we)\b", re.I)
_SERVICE = re.compile(r"\b(?:timers?|alarms?|remind(?:er|ers)?|list|calendar|appointments?|schedule|weather|forecast|temperature|umbrella|music|song|songs|playlist|volume|lights?|lamp|thermostat|"
                      r"news|headlines|recipe|podcast|radio|notes?|spotify|netflix|youtube)\b", re.I)
_BEFORE_NAME = re.compile(r"(?:call:|\"name\":\s*\"|<function=)$")       # what models write right before a tool's name


def lean(reply):
    """How likely `ignore` was at the word that names the tool, 0 to 1, or None when the reply does not say."""
    try:
        said = ""
        for token in reply["choices"][0]["logprobs"]["content"]:
            if _BEFORE_NAME.search(said):
                return min(1.0, sum(math.exp(t["logprob"]) for t in token["top_logprobs"] if t["token"].strip().startswith("ign")))
            said += token["token"]
    except (KeyError, IndexError, TypeError, AttributeError, ValueError):
        pass
    return None


def remark(text, p_ignore, chose=""):
    """High: more likely people talking to each other, or the TV. Low: more likely a request. chose: the tool the model picked."""
    t = " ".join(re.sub(r"[^\w' ]+", " ", text.replace("\u2019", "'")).split())
    words = len(t.split())
    you = bool(_YOU.search(t)) and not _YOU_ASSISTANT.match(t)
    command, question = bool(_COMMAND.match(t) or _FOLLOW_UP.match(t)), bool(_QUESTION.match(t))
    asks = command or question
    p = min(max(p_ignore, SURE), 1 - SURE)
    return (1.5 + 0.65 * math.log(p / (1 - p))
            - 1.8 * (command and not you) - 1.8 * (question and not you) - 1.9 * bool(_SERVICE.search(t)) - 2.4 * (words <= 2)
            + 1.9 * you + 1.3 * bool(_OTHERS.search(t) or (_THEM.search(t) and not asks)) + 1.2 * bool(_MYSELF.search(t)) + 1.2 * (bool(_REPLY.match(t)) and not command) + 0.2 * max(0, words - 10) * (not asks)
            + 1.7 * (chose in ("answer", "ask_claude")))         # it found nothing to do, only something to say
