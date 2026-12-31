from coach.plugin_api import command

NAME = "Strafpunkte"
BESCHREIBUNG = "Zählt Strafpunkte: „Coach, Strafpunkt Max“ und „Coach, Punktestand“"


@command("strafpunkt")
def strafpunkt(ctx, text):
    wer = text.strip().title()
    if not wer:
        return "Wer bekommt den Strafpunkt?"
    ctx.store[wer] = ctx.store.get(wer, 0) + 1
    ctx.store.save()
    return f"{wer} hat jetzt {ctx.store[wer]} Strafpunkte."


@command("punktestand")
def punktestand(ctx, text):
    if not ctx.store:
        return "Noch keine Strafpunkte. Vorbildlich!"
    return ", ".join(f"{name}: {punkte}" for name, punkte in ctx.store.items())
