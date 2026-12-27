"""What the synthetic voices say: the wake phrase, phrases that only sound like it, and ordinary speech. All of it was written for this project."""

# "Hey Jarvis" as espeak writes it, with the accents and lazy pronunciations a household has. (IPA, weight)
WAKE_IPA = [
    ("hˈeɪ dʒˈɑːɹvɪs", 8), ("hˈeɪ dʒˈɑːɹvəs", 4), ("hˈeɪ dʒˈɑːvɪs", 4), ("hˈeɪ dʒˈɑːvəs", 2), ("hˌeɪ dʒˈɑːɹvɪs", 3), ("heɪ dʒˈɑːɹvɪs", 3),
    ("hˈeɪ dʒˈaɾvis", 1), ("hˈeɪ dʒˈɑːɹvˌɪs", 1), ("hˈɛ dʒˈɑːɹvɪs", 1), ("hˈaɪ dʒˈɑːɹvɪs", 1), ("ˈeɪ dʒˈɑːɹvɪs", 1),
]
WAKE_JOIN = [(" ", 7), (", ", 2)]                     # said straight through, or with a small pause
WAKE_END = [(".", 4), ("!", 3), ("?", 2), (",", 3)]

# Must stay silent on these. Half are "hey" with another name, half are the sounds of "jarvis" somewhere else.
NEAR = """hey travis|hey marvin|hey harvey|hey charles|hey james|hey jason|hey jasmine|hey jordan|hey joyce|hey jeremy|hey jack|hey john|hey carla
hey garcia|hey margaret|hey martin|hey mavis|hey davis|hey elvis|hey clovis|hey janice|hey dennis|hey chris|hey alice|hey doris|hey boris|hey morris
hey google|hey siri|hey there|hey guys|hey you|hey buddy|hey dad|hey mom|hey baby|hey stop it|hey what's up|hey come here|hey charlie|hey archie
hey harvest|hey service|hey nervous|hey purpose|hey garbage|hey carving|hey starving|hey jarring|hey jar|hey jars|hey java|hey jargon|hey jalapeno
jar of olives|a jar of this|the jar is empty|jars of honey|the harvest is in|a nervous wreck|at your service|customer service|carve this|carved it
he's starving|we are starving|charge this|charges apply|the charge is|large vista|large vase|far vista|hard of hearing|chart is|target is|the garden is
they starve us|they serve us|may carve this|pay for service|play jazz|play charlie parker|day job is|say java is|stay hard at it|okay jarred is here
jarvis|the jarvis|jarvis is a name|I met mister jarvis|who is jarvis|did jarvis call|ask jarvis about it|and jarvis said no|jarvis cocker sings
hey|hey hey hey|hay|a|hey jen|hey gina|hey joe|hey josh|hey justin|hey julia|hey jamie|hey george|hey jarrod|hey jared|hey jarrett|hey gerald
hey arvin|hey darwin|hey arthur|hey carl|hey mars|hey barb|hey bart|hey parvati|hey tardis|hey artist|hey largest|hey chavez|hey jarl
okay google|alexa|alexa stop|computer|okay nabu|hey mycroft|hey cortana|hey bixby|hey copilot|hey chatty|play service|great service|a harness"""
NEAR = [p.strip() for line in NEAR.splitlines() for p in line.split("|") if p.strip()]

# Commands follow the wake phrase in one breath in some positive clips, and stand alone in negative ones.
SPEECH = """what time is it|what's the weather tomorrow|set a timer for ten minutes|cancel all timers|turn it down a little|play some music
stop|pause|next song please|add milk to the shopping list|remind me to call the dentist at four|what's on my calendar today|show me the dog camera
how long do I boil an egg|who won the game last night|turn off the television|read me the news|good night|thank you|never mind
are you coming to dinner or not|I left my keys on the kitchen table|we should probably leave in about ten minutes|did you feed the dog this morning
that was the best movie I have seen all year|the traffic on the bridge was terrible again|can you pass me the salt please|he said he would be home by six
she's been working on that project for months|let's go to the park when it stops raining|I don't think that's what she meant|put the dishes away before you go
the price of eggs went up again|there are three left in the drawer|my phone is almost dead|it's going to be a long winter
he started the car and drove off|I can't hear you with the water running|the package should arrive on thursday|close the door behind you"""
SPEECH = [p.strip() for line in SPEECH.splitlines() for p in line.split("|") if p.strip()]
