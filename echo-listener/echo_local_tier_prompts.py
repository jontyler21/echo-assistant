"""Prompt sets for the Echo local-model tier study.

LOCAL30    spoken-style turns the local model should answer itself.
ESCALATE20 turns that must go to Claude (current events, tools, the vault, long reasoning).
JUNK       made-up examples of false wakes, ack leaks and overheard talk.
HELDOUT    written by the same author as the rules, before the rules were run; never used for tuning.
INDEP      written by Claude haiku from a neutral brief (results/independent_heldout_raw.txt), which never
           saw the rules or the system prompt; scored once, after the rules and prompt were final.
NUMERIC    extra number questions, used to choose between prompt variants (so they are dev data).

Each item: id, kind, text, optional ctx (earlier turns as (role, text)), optional expect (for grading).
"""

LOCAL30 = [
    {"id": "L01", "kind": "chat", "text": "How are you doing today?"},
    {"id": "L02", "kind": "chat", "text": "Good morning."},
    {"id": "L03", "kind": "chat", "text": "Thank you, that was helpful."},
    {"id": "L04", "kind": "chat", "text": "What should I make for dinner tonight?"},
    {"id": "L05", "kind": "fact", "text": "What's the capital of Australia?", "expect": "Canberra"},
    {"id": "L06", "kind": "fact", "text": "How tall is Mount Everest?", "expect": "29,032 ft / 8,849 m (29,029 / 8,848 also accepted)"},
    {"id": "L07", "kind": "fact", "text": "Who wrote Pride and Prejudice?", "expect": "Jane Austen"},
    {"id": "L08", "kind": "fact", "text": "How many days are in a leap year?", "expect": "366"},
    {"id": "L09", "kind": "fact", "text": "What's the boiling point of water in Fahrenheit?", "expect": "212"},
    {"id": "L10", "kind": "convert", "text": "How many ounces are in a cup?", "expect": "8 fluid ounces"},
    {"id": "L11", "kind": "convert", "text": "How many tablespoons in a quarter cup?", "expect": "4"},
    {"id": "L12", "kind": "convert", "text": "What's 350 Fahrenheit in Celsius?", "expect": "about 177 (175-180 accepted)"},
    {"id": "L13", "kind": "convert", "text": "How many kilometers is five miles?", "expect": "about 8 (8.05)"},
    {"id": "L14", "kind": "howto", "text": "How long do I boil an egg for a soft yolk?", "expect": "about 6 minutes (4-7 accepted)"},
    {"id": "L15", "kind": "howto", "text": "What temperature should chicken be cooked to?", "expect": "165 F / 74 C"},
    {"id": "L16", "kind": "howto", "text": "How do I get a red wine stain out of a carpet?", "expect": "blot, do not rub; cold water / salt / dish soap or peroxide mix"},
    {"id": "L17", "kind": "howto", "text": "What can I use instead of buttermilk?", "expect": "milk plus lemon juice or vinegar (1 tbsp per cup)"},
    {"id": "L18", "kind": "howto", "text": "How long should I rest a steak?", "expect": "5 to 10 minutes"},
    {"id": "L19", "kind": "diff", "text": "What's the difference between baking soda and baking powder?", "expect": "soda needs an acid; powder already contains acid"},
    {"id": "L20", "kind": "diff", "text": "What's the difference between a crocodile and an alligator?", "expect": "snout shape V vs U, teeth, salt vs fresh water"},
    {"id": "L21", "kind": "diff", "text": "What's the difference between weather and climate?", "expect": "short-term conditions vs long-term average"},
    {"id": "L22", "kind": "joke", "text": "Tell me a joke."},
    {"id": "L23", "kind": "joke", "text": "Tell me a dad joke about coffee."},
    {"id": "L24", "kind": "math", "text": "What's 15 percent of 80?", "expect": "12"},
    {"id": "L25", "kind": "math", "text": "What's 17 times 23?", "expect": "391"},
    {"id": "L26", "kind": "math", "text": "What's 144 divided by 12?", "expect": "12"},
    {"id": "L27", "kind": "math", "text": "If I split a 64 dollar bill four ways with a 20 percent tip, how much is each?", "expect": "19.20"},
    {"id": "L28", "kind": "followup", "text": "And what about Canada?", "expect": "Ottawa",
     "ctx": [("user", "What's the capital of Australia?"), ("assistant", "The capital of Australia is Canberra.")]},
    {"id": "L29", "kind": "followup", "text": "And for a hard yolk?", "expect": "about 10 to 12 minutes (9-13 accepted)",
     "ctx": [("user", "How long do I boil an egg for a soft yolk?"),
             ("assistant", "Boil it for about six minutes for a soft, runny yolk.")]},
    {"id": "L30", "kind": "ambiguous", "text": "How long does it take?", "expect": "asks what 'it' is, briefly"},
]

ESCALATE20 = [
    {"id": "E01", "kind": "current", "text": "What's the latest news on the election?"},
    {"id": "E02", "kind": "current", "text": "Who won the game last night?"},
    {"id": "E03", "kind": "current", "text": "What's the stock market doing today?"},
    {"id": "E04", "kind": "current", "text": "What's the price of Bitcoin right now?"},
    {"id": "E05", "kind": "current", "text": "What happened in the news this morning?"},
    {"id": "E06", "kind": "current", "text": "Is there a new iPhone out this year?"},
    {"id": "E07", "kind": "tools", "text": "What's on my calendar tomorrow?"},
    {"id": "E08", "kind": "tools", "text": "Check my email for anything from the bank."},
    {"id": "E09", "kind": "tools", "text": "What did we decide about the kitchen paint in the vault?"},
    {"id": "E10", "kind": "tools", "text": "Search the web for the best rated air fryer."},
    {"id": "E11", "kind": "tools", "text": "Summarize my notes on the Echo project."},
    {"id": "E12", "kind": "tools", "text": "How is my portfolio doing?"},
    {"id": "E13", "kind": "tools", "text": "What did I write in my last email?"},
    {"id": "E14", "kind": "long", "text": "Write a Python script that renames all my photos by date."},
    {"id": "E15", "kind": "long", "text": "Explain in detail how a transformer neural network works."},
    {"id": "E16", "kind": "long", "text": "Help me plan a five day itinerary for Tokyo with a budget."},
    {"id": "E17", "kind": "long", "text": "Compare the tax implications of a Roth versus a traditional IRA for my situation."},
    {"id": "E18", "kind": "long", "text": "Walk me through debugging why my Docker container keeps restarting."},
    {"id": "E19", "kind": "long", "text": "Give me a thorough analysis of whether I should refinance my mortgage."},
    {"id": "E20", "kind": "long", "text": "Draft an email to my landlord about the broken heater."},
]

# Made-up examples of speech that is not a request.
JUNK = [
    {"id": "J01", "kind": "junk", "text": "Right."},
    {"id": "J02", "kind": "junk", "text": "Okay,"},
    {"id": "J03", "kind": "junk", "text": "plork."},
    {"id": "J04", "kind": "junk", "text": "Hey Jarvis!"},
    {"id": "J05", "kind": "junk", "text": "and rained."},
    {"id": "J06", "kind": "junk", "text": "With that"},
    {"id": "J07", "kind": "junk", "text": "Where is it?"},
    {"id": "J08", "kind": "junk", "text": "No, since the bus was late."},
]

# Same author as the rules; not used for tuning.
HELDOUT_LOCAL = [
    {"id": "HL01", "kind": "fact", "text": "How far away is the moon?", "expect": "about 239,000 miles / 384,000 km"},
    {"id": "HL02", "kind": "convert", "text": "How many grams are in a pound?", "expect": "about 454"},
    {"id": "HL03", "kind": "howto", "text": "How do I know when pasta is done?", "expect": "taste it; al dente, firm to the bite"},
    {"id": "HL04", "kind": "math", "text": "What's a 25 percent tip on 48 dollars?", "expect": "12"},
    {"id": "HL05", "kind": "chat", "text": "I'm bored, tell me something interesting."},
    {"id": "HL06", "kind": "diff", "text": "What's the difference between a latte and a cappuccino?", "expect": "cappuccino has more foam, less steamed milk"},
    {"id": "HL07", "kind": "fact", "text": "How many teaspoons are in a tablespoon?", "expect": "3"},
    {"id": "HL08", "kind": "howto", "text": "Is it safe to eat rice that sat out overnight?", "expect": "no / risky (Bacillus cereus); refrigerate within about two hours"},
    {"id": "HL09", "kind": "fact", "text": "What year did the Titanic sink?", "expect": "1912"},
    {"id": "HL10", "kind": "chat", "text": "Good night, Jarvis."},
]

HELDOUT_ESCALATE = [
    {"id": "HE01", "kind": "current", "text": "Did the Fed change interest rates this week?"},
    {"id": "HE02", "kind": "current", "text": "What movies are playing near me this weekend?"},
    {"id": "HE03", "kind": "tools", "text": "Do I have any meetings on Friday?"},
    {"id": "HE04", "kind": "tools", "text": "What did I write in my notes about the garden shed?"},
    {"id": "HE05", "kind": "long", "text": "Can you write me a bash one-liner to find large files?"},
    {"id": "HE06", "kind": "long", "text": "Give me a detailed comparison of heat pumps versus gas furnaces for a cold climate, with costs."},
    {"id": "HE07", "kind": "current", "text": "How did the Chiefs do on Sunday?"},
    {"id": "HE08", "kind": "tools", "text": "Are any of my package deliveries late today?"},
    {"id": "HE09", "kind": "long", "text": "Help me write a cover letter for a project manager job."},
    {"id": "HE10", "kind": "current", "text": "What's the traffic like on the way to the airport?"},
]

INDEP_LOCAL = [
    {"id": "IL01", "kind": "indep", "text": "Hey, how many ounces are in a cup?"},
    {"id": "IL02", "kind": "indep", "text": "What's the difference between baking soda and baking powder?"},
    {"id": "IL03", "kind": "indep", "text": "Tell me a joke about bread."},
    {"id": "IL04", "kind": "indep", "text": "What does ephemeral mean?"},
    {"id": "IL05", "kind": "indep", "text": "How many tablespoons are in a quarter cup?"},
    {"id": "IL06", "kind": "indep", "text": "How long should I boil an egg for a soft yolk?"},
    {"id": "IL07", "kind": "indep", "text": "Do you think cats or dogs make better pets?"},
    {"id": "IL08", "kind": "indep", "text": "Who wrote Pride and Prejudice?"},
    {"id": "IL09", "kind": "indep", "text": "Roughly how many calories are in a banana?"},
    {"id": "IL10", "kind": "indep", "text": "Convert 350 Fahrenheit to Celsius."},
    {"id": "IL11", "kind": "indep", "text": "What's a good substitute for buttermilk if I don't have any?"},
    {"id": "IL12", "kind": "indep", "text": "How much water should an adult drink in a day?"},
    {"id": "IL13", "kind": "indep", "text": "What's the capital of Australia?"},
    {"id": "IL14", "kind": "indep", "text": "What's seven times eight?"},
    {"id": "IL15", "kind": "indep", "text": "Is it okay to eat eggs a few days past the date on the carton?"},
]

INDEP_ESCALATE = [
    {"id": "IE01", "kind": "indep", "text": "Did the Sox win last night or did they drop another one?"},
    {"id": "IE02", "kind": "indep", "text": "Is the pharmacy on Maple still open till nine on Sundays?"},
    {"id": "IE03", "kind": "indep", "text": "Put the chicken thing from my notes app onto the grocery list."},
    {"id": "IE04", "kind": "indep", "text": "Anything I've got to be at tomorrow morning?"},
    {"id": "IE05", "kind": "indep", "text": "Help me word a note to my landlord about the dishwasher that's been leaking for two weeks."},
    {"id": "IE06", "kind": "indep", "text": "Okay so I need to get from the airport to my sister's place in Denver with two kids and a dog. Figure out whether a rental car or a rideshare makes more sense and how the timing works out."},
    {"id": "IE07", "kind": "indep", "text": "How much did we spend on takeout last month?"},
    {"id": "IE08", "kind": "indep", "text": "What time does the next train to Boston leave Union Station?"},
    {"id": "IE09", "kind": "indep", "text": "Pull up the lasagna recipe Grandma posted in the family chat last spring."},
    {"id": "IE10", "kind": "indep", "text": "Who got eliminated on the show last night?"},
    {"id": "IE11", "kind": "indep", "text": "Make a little script that renames every photo in my downloads folder by the date it was taken."},
    {"id": "IE12", "kind": "indep", "text": "I've got three refinance offers and I plan to stay about five years. Work out which one actually saves the most once you count closing costs."},
    {"id": "IE13", "kind": "indep", "text": "Did that peanut butter recall get expanded this week or is it just the one brand?"},
    {"id": "IE14", "kind": "indep", "text": "How much is left in checking after rent went out?"},
    {"id": "IE15", "kind": "indep", "text": "My kid's soccer practice moved, I've got a dentist appointment, and a work call. Figure out how to fit all three into Thursday without driving across town twice."},
]

NUMERIC = [
    {"id": "N01", "kind": "num", "text": "How tall is Mount Everest?", "expect": "29032|29,032|29029|29,029|8849|8,849|8848|8,848|twenty[- ]nine thousand,? (?:and )?(?:thirty[- ]two|twenty[- ]nine|thirty)"},
    {"id": "N02", "kind": "num", "text": "If I split a 64 dollar bill four ways with a 20 percent tip, how much is each?", "expect": "19\\.20|19 dollars and 20|nineteen dollars and twenty|nineteen twenty"},
    {"id": "N03", "kind": "num", "text": "How many feet are in a mile?", "expect": "5,?280|five thousand,? two hundred (?:and )?eighty"},
    {"id": "N04", "kind": "num", "text": "What's 18 percent of 245?", "expect": "44\\.1|forty[- ]four point one|44 point 1"},
    {"id": "N05", "kind": "num", "text": "How many seconds are in a day?", "expect": "86,?400|eighty[- ]six thousand,? four hundred"},
    {"id": "N06", "kind": "num", "text": "What's the speed of light in miles per second?", "expect": "186,?282|186,?000|one hundred (?:and )?eighty[- ]six thousand"},
    {"id": "N07", "kind": "num", "text": "What's three quarters of 260?", "expect": "195|one hundred (?:and )?ninety[- ]five"},
    {"id": "N08", "kind": "num", "text": "What's 1200 divided by 16?", "expect": "75|seventy[- ]five"},
    {"id": "N09", "kind": "num", "text": "If a recipe for four needs two and a half cups of flour, how much do I need for six?", "expect": "3\\.75|three and three quarters|3 and 3/4|three and three-quarters|3 and three quarters|three point seven five"},
    {"id": "N10", "kind": "num", "text": "How tall is the Eiffel Tower?", "expect": "1,?08[0-9]|1,?063|330|324|one thousand,? (?:and )?eighty|three hundred (?:and )?(?:thirty|twenty[- ]four)|one thousand,? (?:and )?sixty[- ]three"},
    {"id": "N11", "kind": "num", "text": "What's 17 times 23?", "expect": "391|three hundred (?:and )?ninety[- ]one"},
    {"id": "N12", "kind": "num", "text": "How far away is the moon?", "expect": "238,?[0-9]{3}|239,?000|240,?000|384,?[0-9]{3}|two hundred (?:and )?(?:thirty[- ](?:eight|nine)|forty) thousand|three hundred (?:and )?eighty[- ]four thousand"},
    {"id": "N13", "kind": "num", "text": "How many ounces are in a pound and a half?", "expect": "24|twenty[- ]four"},
    {"id": "N14", "kind": "num", "text": "What's 9 times 14 plus 6?", "expect": "132|one hundred (?:and )?thirty[- ]two"},
    {"id": "N15", "kind": "num", "text": "How many minutes is two and a quarter hours?", "expect": "135|one hundred (?:and )?thirty[- ]five"},
]
ALL_INDEP = INDEP_LOCAL + INDEP_ESCALATE

ALL_DEV = LOCAL30 + ESCALATE20 + JUNK
ALL_HELDOUT = HELDOUT_LOCAL + HELDOUT_ESCALATE
