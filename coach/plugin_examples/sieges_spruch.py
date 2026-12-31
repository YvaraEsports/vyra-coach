from coach.plugin_api import on

NAME = "Sieges-Spruch"
BESCHREIBUNG = "Sagt nach jeder Map einen Spruch und zählt eure Siegesserie."


@on("match_end")
def nach_dem_match(ctx, data):
    serie = ctx.store.get("serie", 0) + 1 if data["won"] else 0
    ctx.store["serie"] = serie
    ctx.store.save()
    if serie >= 3:
        ctx.say(f"{serie} Siege in Folge, ihr seid heiß!")
    elif data["won"]:
        ctx.say("Sauber gewonnen. Weiter so!")
