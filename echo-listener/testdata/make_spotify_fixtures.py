#!/usr/bin/env python3
"""Writes spotify_search_fixtures.json: search answers in Spotify's format with invented artists, songs and podcasts.
Run after changing the catalogue:  python3 make_spotify_fixtures.py"""
import json, os

ALL, SONG = "artist,track,album,playlist,show", "track,album,artist,show"
_n = 0


def item(kind, name, **more):
    global _n
    _n += 1
    return {"name": name, "uri": f"spotify:{kind}:made-up-{_n:04d}", "type": kind, **more}


def by(*names):
    return [{"name": n} for n in names]


def tracks(*rows):          # (title, artist, album)
    return {"items": [item("track", t, artists=by(a), album={"name": al}) for t, a, al in rows]}


def albums(*rows):          # (title, artist, album_type)
    return {"items": [item("album", t, album_type=k, artists=by(a)) for t, a, k in rows]}


def plain(kind, *names):
    return {"items": [item(kind, n) for n in names]}


def shows(*rows):           # (name, episodes)
    return {"items": [item("show", n, total_episodes=e) for n, e in rows]}


def answer(tr, ar, al, sh, pl=None):
    out = {"tracks": tracks(*tr), "artists": plain("artist", *ar), "albums": albums(*al), "shows": shows(*sh)}
    if pl is not None:
        out["playlists"] = plain("playlist", *pl)
    return out


FOX, HARBOR = "The Tin Foxes", ("Blue Harbor - Remastered 2015", "The Tin Foxes", "Blue Harbor")
FALCON, MOTEL = "Falcons", ("Motel Arizona - 2013 Remaster", "Falcons", "Motel Arizona (2013 Remaster)")
QUILL = [("The Marla Quill Show", 474), ("Quiet Evenings", 380), ("The Long Table", 2046)]

FIXTURES = {
    "Play Marla Quill's podcast on Spotify.": [("marla quill", "show", {"shows": shows(*QUILL)})],
    "Play Marla Quill.": [("marla quill", ALL, answer(
        [("Marla Quill", "Dusty Pete", "Porch Songs"), ("Marla Quill (Skit)", "The Skitters", "Late Laughs")],
        ["Marlon Quilt", "Maria Quin"], [("Marla Quill", "Dusty Pete", "single")], QUILL, ["Marla Quill picks", "Evening talk"]))],
    "Play cop her lan terns.": [("cop her lan terns", ALL, answer(
        [("Stairs of Rain", "Copper Lanterns", "Fourth Light"), ("Long Way Down", "Copper Lanterns", "Second Light")],
        ["Copper Lanterns", "Lantern Row"], [("Fourth Light", "Copper Lanterns", "album")], [("Lantern Stories", 40)], ["This Is Copper Lanterns"]))],
    "Play Blue Harbor by the Tin Foxes.": [
        ("track:blue harbor artist:the tin foxes", "track", {"tracks": tracks(HARBOR, ("Blue Harbor - Live", FOX, "On the Roof"))}),
        ("blue harbor the tin foxes", SONG, answer([HARBOR, ("Blue Harbor", "Brass Choir", "Tributes")], [FOX, "The Tin Boxes"],
                                                 [("Blue Harbor", FOX, "single"), ("Mill Lane", FOX, "album")], [("Tin Foxes Track by Track", 60)]))],
    "Play Call My Auntie.": [("call my auntie", ALL, answer(
        [("Call My Auntie", "Lil Bramble", "Call My Auntie"), ("Call Your Auntie", "Sunny Vale", "Numbers")],
        ["Auntie Mo"], [("Call My Auntie", "Lil Bramble", "single")], [("Call My Auntie", 512), ("Auntie Talk", 20)], ["Call my auntie mix"]))],
    "Play Hey Oh.": [("hey oh", ALL, answer(
        [("Hey Oh!", "Parkcast", "Two Halves"), ("Hey Oh! - Radio Mix", "Parkcast", "Hey Oh!"), ("Hey Oh", "Slow Marigold", "Covers One"),
         ("Hey Oh", "Kitchen Quartet", "Strings Attached"), ("Hey Oh", "The Night Buses", "Unplugged")],
        ["Hey Ohio", "Oh Hey"], [("Hey Oh!", "Parkcast", "single"), ("Hey Oh", "Slow Marigold", "single")], [("Hey OH", 164), ("Oh, Hey There", 30)], ["Hey oh party"]))],
    "Play Ned Harlow.": [("ned harlow", ALL, answer(
        [("Ned Harlow", "Rhyme Shed", "Shed One"), ("Barn Door Bit", "Ned Harlow", "Live at the Barn"), ("Goats", "Ned Harlow", "Live at the Barn"),
         ("Tractor Story", "Ned Harlow", "Live at the Barn"), ("Encore", "Ned Harlow", "Live at the Barn")], ["Ned Harlow", "Ted Marlow"], [("Live at the Barn", "Ned Harlow", "album")],
        [("The Ned Harlow Experience", 2786), ("Ned Harlow Recap", 90)], ["Ned Harlow best of"]))],
    "Play some jazz.": [("jazz", "playlist", {"playlists": plain("playlist", "Jazz at Dusk", "Coffee Jazz", "Rainy Jazz")})],
    "Play Mill Lane.": [("mill lane", ALL, answer(
        [("Come Along - Remastered 2009", FOX, "Mill Lane (Remastered)"), ("Mill Lane", "Alley Cats", "Corners")],
        ["Mill Lane Singers", FOX], [("Mill Lane (Remastered)", FOX, "album"), ("Mill Lane Revisited", "Brass Choir", "album")],
        [("Mill Lane Stories", 12)], ["Mill Lane complete"]))],
    "Play Motel Arizona by the Falcons.": [
        ("track:motel arizona artist:the falcons", "track", {"tracks": tracks(MOTEL, ("Motel Arizona - Live", FALCON, "Thaw"))}),
        ("motel arizona the falcons", SONG, answer([MOTEL, ("Motel Arizona", "Gypsum Kings", "Covers")], [FALCON, "Falcon Road"],
                                                 [("Motel Arizona (2013 Remaster)", FALCON, "album")], [("Motel Stories", 45)]))],
    "Play the Notebook of a Baker.": [("the notebook of a baker", ALL, answer(
        [("Notebook of a Baker", "Flour Boys", "Crumbs")], ["The Bakers"], [("Notebook", "Flour Boys", "single")],
        [("The Notebook Of A Baker with Olaf Brandt", 640), ("Baker's Notes", 15)], ["Baker mornings"]))],
    "Play Timmy Fendricks.": [("timmy fendricks", ALL, answer(
        [("All Along the Clocktower", "Timi Fendrix", "Electric Farmland"), ("Violet Haze", "Timi Fendrix", "Are You Ready")],
        ["Timi Fendrix", "Tim Hendry"], [("Electric Farmland", "Timi Fendrix", "album")], [("Guitar Evenings", 33)], ["This Is Timi Fendrix"]))],
    "Play some Rob Farley.": [("rob farley", ALL, answer(
        [("Three Little Boats", "Rob Farley & The Whalers", "Harbour"), ("One Sun", "Rob Farley & The Whalers", "Harbour")],
        ["Rob Farley & The Whalers", "Rob Farley"], [("Harbour", "Rob Farley & The Whalers", "album")], [("Farley Facts", 9)], ["This Is Rob Farley"]))],
    "Play Glow.": [("glow", ALL, answer(
        [("Glow", "Zanélle", "I Am"), ("Glow", "Lantern Row", "Night Work"), ("Glow", "DJ Pepper", "Glow")],
        ["Glow", "Glowworm"], [("Glow", "Glow", "album"), ("Glow", "DJ Pepper", "single")], [("Glow", 210)], ["Glow mix"]))],
}

if __name__ == "__main__":
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "spotify_search_fixtures.json"), "w") as f:
        json.dump(FIXTURES, f, ensure_ascii=False, indent=1)
        f.write("\n")
