from coach.plugin_api import every

NAME = "Trink-Erinnerung"
BESCHREIBUNG = "Erinnert alle 45 Minuten ans Trinken, aber nie mitten im Match."


@every(minutes=45)
def erinnern(ctx):
    if not ctx.match["active"]:
        ctx.say("Kurze Erinnerung: Trinkt mal einen Schluck Wasser.")
