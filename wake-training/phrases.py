"""What the synthetic voices say: the wake phrases, phrases that only sound like them, and ordinary speech. All of it was written for this project.

PHRASES holds one entry per wake word model. The name is also the name of the model file, and what the listener asks the wake word container for.
"""
from dataclasses import dataclass

WAKE_JOIN = [(" ", 7), (", ", 2)]                     # said straight through, or with a small pause
WAKE_END = [(".", 4), ("!", 3), ("?", 2), (",", 3)]


@dataclass(frozen=True)
class Phrase:
    text: str             # as it is written, which is also how the test voices read it
    ipa: list             # as espeak writes it, with the accents and lazy pronunciations a household has: (IPA, weight)
    near: list            # must stay silent on these
    unseen: list          # the same, but only for the test: the model never learns them
    seconds: tuple        # shortest and longest good recording; outside it the voice stumbled
    openings: tuple = ()  # what people say in front of it: (text, weight). Empty text: nothing. Half of the near phrases get one too
    takes: tuple = (10, 7)       # recordings of the phrase and of near phrases, per voice


def split(lines: str) -> list:
    return [p.strip() for line in lines.splitlines() for p in line.split("|") if p.strip()]


HEY_JARVIS_IPA = [
    ("hˈeɪ dʒˈɑːɹvɪs", 8), ("hˈeɪ dʒˈɑːɹvəs", 4), ("hˈeɪ dʒˈɑːvɪs", 4), ("hˈeɪ dʒˈɑːvəs", 2), ("hˌeɪ dʒˈɑːɹvɪs", 3), ("heɪ dʒˈɑːɹvɪs", 3),
    ("hˈeɪ dʒˈaɾvis", 1), ("hˈeɪ dʒˈɑːɹvˌɪs", 1), ("hˈɛ dʒˈɑːɹvɪs", 1), ("hˈaɪ dʒˈɑːɹvɪs", 1), ("ˈeɪ dʒˈɑːɹvɪs", 1),
]

# Half are "hey" with another name, half are the sounds of "jarvis" somewhere else.
HEY_JARVIS_NEAR = split("""hey travis|hey marvin|hey harvey|hey charles|hey james|hey jason|hey jasmine|hey jordan|hey joyce|hey jeremy|hey jack|hey john|hey carla
hey garcia|hey margaret|hey martin|hey mavis|hey davis|hey elvis|hey clovis|hey janice|hey dennis|hey chris|hey alice|hey doris|hey boris|hey morris
hey google|hey siri|hey there|hey guys|hey you|hey buddy|hey dad|hey mom|hey baby|hey stop it|hey what's up|hey come here|hey charlie|hey archie
hey harvest|hey service|hey nervous|hey purpose|hey garbage|hey carving|hey starving|hey jarring|hey jar|hey jars|hey java|hey jargon|hey jalapeno
jar of olives|a jar of this|the jar is empty|jars of honey|the harvest is in|a nervous wreck|at your service|customer service|carve this|carved it
he's starving|we are starving|charge this|charges apply|the charge is|large vista|large vase|far vista|hard of hearing|chart is|target is|the garden is
they starve us|they serve us|may carve this|pay for service|play jazz|play charlie parker|day job is|say java is|stay hard at it|okay jarred is here
jarvis|the jarvis|jarvis is a name|I met mister jarvis|who is jarvis|did jarvis call|ask jarvis about it|and jarvis said no|jarvis cocker sings
hey|hey hey hey|hay|a|hey jen|hey gina|hey joe|hey josh|hey justin|hey julia|hey jamie|hey george|hey jarrod|hey jared|hey jarrett|hey gerald
hey arvin|hey darwin|hey arthur|hey carl|hey mars|hey barb|hey bart|hey parvati|hey tardis|hey artist|hey largest|hey chavez|hey jarl
okay google|alexa|alexa stop|computer|okay nabu|hey mycroft|hey cortana|hey bixby|hey copilot|hey chatty|play service|great service|a harness""")

# Commands follow the wake phrase in one breath in some positive clips, and stand alone in negative ones.
SPEECH = split("""what time is it|what's the weather tomorrow|set a timer for ten minutes|cancel all timers|turn it down a little|play some music
stop|pause|next song please|add milk to the shopping list|remind me to call the dentist at four|what's on my calendar today|show me the dog camera
how long do I boil an egg|who won the game last night|turn off the television|read me the news|good night|thank you|never mind
are you coming to dinner or not|I left my keys on the kitchen table|we should probably leave in about ten minutes|did you feed the dog this morning
that was the best movie I have seen all year|the traffic on the bridge was terrible again|can you pass me the salt please|he said he would be home by six
she's been working on that project for months|let's go to the park when it stops raining|I don't think that's what she meant|put the dishes away before you go
the price of eggs went up again|there are three left in the drawer|my phone is almost dead|it's going to be a long winter
he started the car and drove off|I can't hear you with the water running|the package should arrive on thursday|close the door behind you""")

# "Nocti" is said NOK-tee. With "okay" in front the sounds to refuse are "okay" with another word; alone, they are the ends and beginnings of everyday words.
OKAY_NOCTI_IPA = [
    ("oʊkˈeɪ nˈɑːkti", 8), ("ˌoʊkˈeɪ nˈɑːkti", 4), ("oʊkeɪ nˈɑːkti", 3), ("oʊkˈeɪ nˈɔːkti", 3), ("əkˈeɪ nˈɑːkti", 2), ("kˈeɪ nˈɑːkti", 2),
    ("oʊkˈeɪ nˈɑːktɪ", 2), ("ˈoʊkeɪ nˈɑːkti", 1), ("oʊkˈeɪ nˈɑkti", 1), ("oʊkˈeɪ nˈoʊkti", 1),
]
NOCTI_IPA = [("nˈɑːkti", 8), ("nˈɔːkti", 3), ("nˈɑːktɪ", 2), ("nˈɑkti", 2), ("nˈɑːktˌi", 1), ("nˈoʊkti", 1)]

OKAY_NOCTI_NEAR = split("""okay naughty|okay not he|okay not me|okay not the|okay not today|okay not tea|okay not that|okay not yet|okay not really|okay knock it off
okay knock|okay knock twice|okay knocked it|okay notice|okay nobody|okay nothing|okay next|okay nick|okay nancy|okay nicky|okay nora|okay noted|okay now
okay no|okay no tea|okay nice|okay nearly|okay nachos|okay an octave|okay october|okay doctor|okay hockey|okay rocky|okay lucky|okay ricky|okay marty
okay party|okay body|okay google|okay nabu|okay jarvis|okay computer|okay so if|okay then|okay well|okay okay|okay thanks|okay bye|okay let's go|okay
hey naughty|hey not he|hey knock|naughty|notice|not he|nachos|knocked it|not easy|not even|that was naughty|he was very naughty|it was not me
that is not easy|did you knock|two weeks notice|today not me|say not he|they knocked it over|they not only sing|may not eat|day nocturnal animals
alexa|hey siri|hey google|computer|okay not one of these|okay not in here|okay not kidding|okay knock knock|okay nap time|okay neck tie|okay necktie""")
NOCTI_NEAR = split("""naughty|naughty|notice|notice|knocked it|not he|not he|nachos|not me|not tea|not the|not today|not easy|not even|not eating|not kidding|knock it off
knock|knock twice|knock knock|knocked it over|knock the door|nothing|nobody|noted|nancy|nicky|nick|next|necktie|nap time|no tea|note he|nifty|nasty
it was not me|that is not easy|did you knock|please give two weeks notice|he was very naughty|do not eat that|I did not even look|we are not here
october|octopus|an octave|doctor|the doctor is in|octane|hockey|rocky|lucky|ricky|smoky|jockey|party|body|shoddy|spotty|snotty|potty|knotty
nocturnal|a nocturnal animal|nautical|nautilus|narcotic|nectar|night key|nook|knack|knee|hot tea|lock tea time|lock the door|rock the boat
locked it|blocked it|rocked it|docked it|stocked it|cocktail|tactic|nostalgic|a naughty boy|do you notice|I noticed it|on notice|not key
alexa|okay google|hey siri|hey google|computer|hey not he|okay naughty|hey naughty|gnocchi|nokia|nikki|donkey|monkey|nutty|natty|ninety""")

# "Hey Nocti", "Listen, Nocti": the model should wake to the name whatever is said in front of it. "Oh" and "wake up" are left out on purpose, so that
# the test shows how it does with an opening it never heard.
OPENINGS = (("", 16), ("hey", 8), ("okay", 8), ("hi", 4), ("listen", 4), ("hello", 3), ("yo", 2), ("alright", 2), ("excuse me", 2), ("good morning", 2),
            ("good night", 1), ("good evening", 1), ("hey there", 1), ("so", 1), ("and", 1), ("now", 1), ("please", 1), ("thanks", 1), ("come on", 1),
            ("tell me", 1), ("ask", 1))
TEST_OPENINGS = ["Hey", "Hi", "Hello", "Yo", "Listen", "Alright", "Excuse me", "Good morning", "Wake up", "Oh"]

PHRASES = {
    "hey_jarvis": Phrase("Hey Jarvis", HEY_JARVIS_IPA, HEY_JARVIS_NEAR, [], (0.35, 1.6)),
    "okay_nocti": Phrase("Okay Nocti", OKAY_NOCTI_IPA, OKAY_NOCTI_NEAR, split("""okay knock three times|okay novelty|okay lobster|okay noxious|okay locked in
okay nugget|okay actually|okay knocking|okay not easy|okay nutty|okay hot tea|okay talk to me|okay mocktail|okay naptime|okay in october"""), (0.35, 1.6)),
    "nocti": Phrase("Nocti", NOCTI_IPA, NOCTI_NEAR, split("""novelty|noxious|lobster|knocking|nugget|not easily|knock three times|naughtily|locked in|talk to me|I was not telling you
mocktail|he noticed me|not teasing|nor he|notify|not key lime|the clock ticks|an occupied room"""), (0.2, 1.9), OPENINGS, (16, 12)),
}
