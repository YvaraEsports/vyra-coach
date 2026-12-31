import random

from coach.plugin_api import command

NAME = "Map-Würfel"
BESCHREIBUNG = "„Coach, würfel eine Map“ sucht eine Map fürs Training aus. Trag unten eure Maps ein."

MAPS = ["Map 1", "Map 2", "Map 3"]
MODI = ["Hardpoint", "Search and Destroy", "Hijack"]


@command("würfel", "würfel eine map", "roll")
def wuerfel(ctx, text):
    return f"Ihr spielt {random.choice(MODI)} auf {random.choice(MAPS)}."
