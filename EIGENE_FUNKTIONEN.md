# Eigene Funktionen für Yvara AI

Du kannst Yvara AI neue Dinge beibringen, ohne auf ein Update zu warten. Eine Funktion ist eine kleine Python-Datei in
`data/plugins`. Updates lassen diesen Ordner in Ruhe.

## In drei Schritten

1. App öffnen, Tab **🧩 Werkstatt**.
2. Wunsch beschreiben und **Von der KI schreiben lassen**, eine **Vorlage** laden oder leer anfangen.
3. **Speichern und einschalten**. Die App zeigt dir vorher auffällige Stellen im Code.

Änderst du eine Funktion, ist sie erst mal wieder aus. Du schaltest immer genau den Stand ein, den du gesehen hast.

## Das kleinste Beispiel

```python
from coach.plugin_api import command

NAME = "Begrüßung"
BESCHREIBUNG = "Sagt Hallo: „Coach, begrüße Max“"

@command("begrüße")
def begruessen(ctx, text):
    return f"Hallo {text}, schön, dass du da bist!"
```

Danach sagst du „Coach, begrüße Max“ oder schreibst im Chat „begrüße Max“. In `text` steht alles, was nach dem Befehl kam.

## Wann läuft meine Funktion?

| Zeile über der Funktion | Funktion | Läuft |
|---|---|---|
| `@command("wort", "anderes wort")` | `def f(ctx, text)` | bei „Coach, wort …“ oder im Chat |
| `@on("match_end")` | `def f(ctx, data)` | wenn etwas passiert (Liste unten) |
| `@every(minutes=30)` | `def f(ctx)` | regelmäßig, mindestens 1 Minute Abstand |
| `@tool("name", "wofür", {"ort": "Name der Map"})` | `def f(ctx, ort)` | wenn die KI es im Chat braucht |

Ereignisse und was in `data` steht:

| Ereignis | Felder |
|---|---|
| `match_start` | mode, map, opponent |
| `match_end` | match_id, mode, map, opponent, ours, enemy, won |
| `round_end` | round, won |
| `heard` | text, lang, source (jeder erkannte Satz) |
| `answer` | question, reply, lang |

## Was kann `ctx`?

| | |
|---|---|
| `ctx.say("Text")` | laut sagen |
| `return "Text"` | Antwort auf einen Befehl |
| `ctx.store["max"] = 3` und `ctx.store.save()` | Werte merken, auch nach einem Neustart |
| `ctx.match` | laufendes Match: active, mode, map, opponent, ours, enemy |
| `ctx.players`, `ctx.team`, `ctx.lang` | Spielernamen, Teamname, Sprache („de“/„en“) |
| `ctx.remember("Fakt")` | dauerhaft ins Team-Gedächtnis |
| `await ctx.ask("Frage")` | die KI fragen (nur in `async def`) |
| `await ctx.post("Text")` | in den Discord-Report-Kanal (nur wenn das in den Einstellungen an ist) |
| `ctx.log.info("Text")` | in die Konsole schreiben |

Mit KI:

```python
from coach.plugin_api import command

NAME = "Motivation"

@command("motivation")
async def motivation(ctx, text):
    return await ctx.ask("Ein kurzer Motivationsspruch für ein Call-of-Duty-Team")
```

## Wenn etwas nicht klappt

- Die Werkstatt zeigt Fehler mit Zeilennummer. Tipp: Einrückungen sind in Python wichtig (4 Leerzeichen).
- Stürzt eine Funktion ab oder braucht sie zu lange, wartet Yvara AI nicht darauf und läuft weiter. Nach mehreren Fehlern schaltet sie die Funktion ab.
- Alles abschalten: in `config.yaml` `plugins.enabled: false`.

## Sicherheit

Eine eingeschaltete Funktion darf alles, was Yvara AI auf deinem Computer darf, auch Dateien lesen und löschen. Schalte nur Code
ein, den du verstehst oder dessen Quelle du vertraust. Die Netzwerk-Sperre von Yvara AI gilt weiter, ersetzt aber keine
Prüfung. Über Discord kann niemand Funktionen anlegen oder einschalten.
