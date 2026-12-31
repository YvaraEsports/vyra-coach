from coach.plugin_api import command, tool

NAME = "Spitznamen"
BESCHREIBUNG = "„Coach, Spitzname für Max“ lässt die KI einen erfinden. Im Chat kennt sie danach alle Spitznamen."


@command("spitzname für", "spitzname")
async def spitzname(ctx, text):
    if not text:
        return "Für wen denn?"
    name = await ctx.ask(f"Erfinde einen lustigen, netten Gamer-Spitznamen für {text}. Antworte nur mit dem Namen.")
    if not name:
        return "Mir fällt gerade nichts ein."
    ctx.store[text.title()] = name.strip()[:40]
    ctx.store.save()
    return f"{text.title()} heißt ab jetzt {name.strip()[:40]}."


@tool("spitznamen_liste", "Zeigt die Spitznamen der Spieler")
def liste(ctx):
    return ", ".join(f"{k}: {v}" for k, v in ctx.store.items()) or "Noch keine Spitznamen."
