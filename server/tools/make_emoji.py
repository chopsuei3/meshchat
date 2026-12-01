# meshchat-server tool. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Writes ui/emoji.json, the emoji the picker offers, :shortcode: names
(the Unicode name, plus common aliases such as :+1: and :tada:), and the
emoji reactions may use. Run it again only to change the list:

    python3 tools/make_emoji.py

The list sticks to emoji most phones and computers have fonts for.
"""

import json
import os
import unicodedata

GROUPS = [
    ("Smileys", "😀😃😄😁😆😅🤣😂🙂🙃😉😊😇🥰😍🤩😘😗😚😙😋😛😜🤪😝🤑🤗🤭🤫🤔🤐🤨😐😑😶😏😒🙄😬🤥😌😔😪"
                "🤤😴😷🤒🤕🤢🤮🤧🥵🥶🥴😵🤯🤠🥳😎🤓🧐😕😟🙁☹😮😯😲😳🥺😦😧😨😰😥😢😭😱😖😣😞😓😩😫🥱😤😡😠"
                "🤬😈👿💀☠💩🤡👻👽👾🤖"),
    ("People", "👋🤚🖐✋🖖👌🤏✌🤞🤟🤘🤙👈👉👆👇☝👍👎✊👊🤛🤜👏🙌👐🤲🤝🙏✍💪👀👁👂👃🧠👤👥🧑👨👩🧓"
               "👶👮🕵💂👷🤴👸🧔👱🙋🙅🙆💁🙇🤦🤷🏃🚶🧍🧎"),
    ("Hearts & symbols", "❤🧡💛💚💙💜🤎🖤🤍💔❣💕💞💓💗💖💘💝💯💢💥💫💦💨💬💭💤✅☑✔❌❎➕➖➗✖❓❔❕❗‼⁉"
                         "⚠⛔🚫🆘🆗🆕🆓🆙🆒🔴🟠🟡🟢🔵🟣⚫⚪🟥🟧🟨🟩🟦⭐🌟✨⚡🔥💡🔔🔕📣📢♻🔁🔄⏩⏪▶ℹ🔞"),
    ("Nature & weather", "☀🌤⛅🌥☁🌦🌧⛈🌩🌨❄☃⛄🌬🌪🌫🌈☔💧🌊🌋🏔⛰🌄🌅🌇🌃🌌🌙🌛🌍🌎🌏🪐☄🌲🌳🌴🌵🌾🌿☘"
                         "🍀🍁🍂🍃🌸🌼🌻🌹🌷🐶🐱🐭🐹🐰🦊🐻🐼🐨🐯🦁🐮🐷🐸🐵🐔🐧🐦🐤🦆🦅🦉🦇🐺🐴🦄🐝🐛🦋🐌🐞🐜"
                         "🕷🐢🐍🦎🐙🦀🐬🐳🐋🦈🐟🐊🦓🦒🐘🦌🐄🐎🐑🐐🐓🦃🐕🐈🐿🦔"),
    ("Food & drink", "🍏🍎🍐🍊🍋🍌🍉🍇🍓🍒🍑🥭🍍🥥🥝🍅🥑🥦🥕🌽🌶🥔🍞🥐🥖🥨🧀🥚🍳🥓🥩🍗🍖🌭🍔🍟🍕🥪🌮🌯🥗"
                     "🍝🍜🍲🍛🍣🍱🍤🍙🍚🍦🥧🧁🍰🎂🍮🍭🍬🍫🍿🍩🍪🥜🍯🥛☕🍵🧃🥤🍺🍻🥂🍷🥃🍸🍹🍾🧊🍴🍽"),
    ("Activities & travel", "🎉🎊🎁🎈🎀🏆🥇🥈🥉🏅🎖🎫🎪🎭🎨🎬🎤🎧🎼🎹🥁🎷🎺🎸🎻🎲🎯🎳🎮🧩⚽🏀🏈⚾🎾🏐🏉🏓"
                            "⛳🏹🎣🥊🎿🏂🏋🚴🚵🚗🚕🚙🚌🚎🏎🚓🚑🚒🚐🚚🚛🚜🛴🚲🛵🏍🚨🚔🚍🚘🚖🚡🚠🚃🚋🚄🚅🚂🚆"
                            "🚇🚉✈🛫🛬🛩💺🛰🚀🛸🚁🛶⛵🚤🛥🛳⛴🚢⚓⛽🚧🚦🚥🗺🗿🗽🗼🏰🏯🏟🎡🎢🎠⛲⛱🏖🏝🏜⛺🏠🏡🏘"
                            "🏚🏗🏭🏢🏬🏣🏤🏥🏦🏨🏪🏫🏩💒🏛⛪🛤🛣🏞"),
    ("Objects", "📻📡📶📳📴📱📲☎📞📟📠🔋🔌💻🖥🖨⌨🖱💽💾💿📀🎥📷📸📹📼🔍🔎🕯💡🔦🏮📔📕📖📗📘📙📚📓📒"
                "📃📜📄📰🗞📑🔖🏷💰💵💸💳🧾✉📧📨📩📤📥📦📫📪📬📭📮🗳✏✒🖊🖌🖍📝💼📁📂🗂📅📆🗒🗓📇📈📉"
                "📊📋📌📍📎🖇📏📐✂🗃🗄🗑🔒🔓🔐🔑🗝🔨🪓⛏⚒🛠🗡⚔🛡🔧🔩⚙🗜⚖🔗⛓🧰🧲⚗🧪🧬🔬🔭🩺💊🩹🚪🛏"
                "🛋🚽🚿🛁🧴🧷🧹🧺🧻🧼🧽🧯🛒⚰🧭⏰⏱⏲⌚⏳⌛🌡"),
    ("Flags", ["🏁", "🚩", "🎌", "🏴", "🏳", "🇺🇸", "🇨🇦", "🇲🇽", "🇬🇧", "🇯🇵"]),
]

# Single characters that already show as emoji; any other character below
# U+1F000, and those listed in TEXT_STYLE, get U+FE0F so they show as emoji too.
EMOJI_STYLE = set("⌚⌛⏩⏪⏫⏬⏰⏳◽◾☔☕♈♉♊♋♌♍♎♏♐♑♒♓♿⚓⚡⚪⚫⚽⚾⛄⛅⛎⛔⛪⛲⛳⛵⛺⛽✅✊✋✨❌❎❓❔❕❗➕➖➗➰➿⬛⬜⭐⭕")
TEXT_STYLE = set("🌡🌤🌥🌦🌧🌨🌩🌪🌫🌬🌶🍽🎖🎗🎙🎚🎛🎞🎟🏋🏌🏍🏎🏔🏕🏖🏗🏘🏙🏚🏛🏜🏝🏞🏟🏳🏵🏷🐿👁📽🕉🕊🕯🕰🕳"
                 "🕴🕵🕶🕷🕸🕹🖇🖊🖋🖌🖍🖐🖥🖨🖱🖲🖼🗂🗃🗄🗑🗒🗓🗜🗝🗞🗡🗣🗨🗯🗳🗺🛋🛍🛎🛏🛠🛡🛢🛣🛤🛥🛩🛰🛳")

FLAG_NAMES = {"🇺🇸": "flag_united_states", "🇨🇦": "flag_canada", "🇲🇽": "flag_mexico",
              "🇬🇧": "flag_united_kingdom", "🇯🇵": "flag_japan"}

ALIASES = {
    "👍": "+1 thumbsup", "👎": "-1 thumbsdown", "❤": "heart", "😂": "joy", "🤣": "rofl", "😀": "grinning",
    "😃": "smiley", "😄": "smile", "😁": "grin", "😆": "laughing", "😅": "sweat_smile", "😉": "wink",
    "😊": "blush", "😍": "heart_eyes", "😘": "kissing_heart", "😎": "sunglasses", "🤔": "thinking",
    "😢": "cry", "😭": "sob", "😡": "rage", "😠": "angry", "😮": "open_mouth", "😱": "scream",
    "😴": "sleeping", "🙄": "eye_roll", "🙂": "slight_smile", "🥳": "party", "🙏": "pray thanks",
    "👏": "clap", "🙌": "raised_hands", "👋": "wave hello", "👌": "ok_hand", "✌": "v peace",
    "🤞": "crossed_fingers", "💪": "muscle", "👀": "eyes", "🔥": "fire", "💯": "100",
    "✅": "check white_check_mark", "✔": "heavy_check_mark", "❌": "x", "⚠": "warning", "🆘": "sos",
    "🆗": "ok", "🎉": "tada", "🚀": "rocket", "⭐": "star", "✨": "sparkles", "⚡": "zap", "💡": "bulb idea",
    "📻": "radio", "📡": "satellite antenna", "📶": "signal", "🔋": "battery", "🔌": "plug",
    "☀": "sunny sun", "☁": "cloud", "🌧": "rain", "⛈": "storm thunderstorm", "❄": "snowflake snow",
    "🌊": "ocean", "☕": "coffee", "🍕": "pizza", "🍺": "beer", "🎂": "birthday", "🚗": "car",
    "🚑": "ambulance", "🚒": "fire_engine", "🚓": "police_car", "✈": "airplane plane", "🚁": "helicopter",
    "🏠": "house home", "🗺": "map", "🧭": "compass", "📍": "pin round_pushpin", "📞": "phone",
    "💬": "speech", "🤝": "handshake", "🤷": "shrug", "🤦": "facepalm", "👍": "+1 thumbsup",
    "🙋": "raising_hand", "🧯": "fire_extinguisher", "🩹": "bandage", "🏥": "hospital", "⛽": "fuel gas",
}


def styled(char):
    if len(char) == 1 and ((ord(char) < 0x1F000 and char not in EMOJI_STYLE) or char in TEXT_STYLE):
        return char + "️"
    return char


def name_of(char):
    if char in FLAG_NAMES:
        return FLAG_NAMES[char]
    name = unicodedata.name(char).lower().replace(" ", "_").replace("-", "_")
    for suffix in ("_sign", "_symbol"):
        if name.endswith(suffix) and name != suffix[1:]:
            name = name[: -len(suffix)]
    return name


def main():
    groups, seen, names = [], set(), set()
    for title, chars in GROUPS:
        entries = []
        for char in (chars if isinstance(chars, list) else list(chars)):
            if char in seen:
                continue
            seen.add(char)
            name = name_of(char)
            if name in names:  # e.g. NO ENTRY and NO ENTRY SIGN: keep the full name
                name = unicodedata.name(char).lower().replace(" ", "_").replace("-", "_")
            names.add(name)
            entries.append([styled(char), name, ALIASES.get(char, "")])
        groups.append({"name": title, "icon": entries[0][0], "emoji": entries})
    # Every :code: names one emoji: drop aliases that repeat a name in use.
    taken = set(names)
    for group in groups:
        for entry in group["emoji"]:
            kept = []
            for alias in entry[2].split():
                if alias not in taken:
                    taken.add(alias)
                    kept.append(alias)
            entry[2] = " ".join(kept)
    out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ui", "emoji.json")
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"version": 1, "groups": groups}, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    print("%s: %d emoji in %d groups" % (out, len(seen), len(groups)))


if __name__ == "__main__":
    main()
