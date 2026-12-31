"""Allround-Fähigkeiten von Yvara AI: Bilder, Videos, Dateien, Recherche – alles lokal (Tab „Studio“).

media.py   Videos schneiden und bearbeiten (ffmpeg)
images.py  Bilder bearbeiten (Pillow)
genai.py   Bilder und kurze Videos erzeugen (eigene Python-Umgebung, genai_worker.py)
files.py   Zugriff auf freigegebene Ordner dieses Computers
research.py Internet-Recherche, nur nach Rückfrage
actions.py Liste aller Fähigkeiten mit Regeln, was vorher gefragt werden muss
studio.py  Aufträge: planen, ausführen, nachfragen, aus Feedback lernen
"""


class SkillError(Exception):
    """Fehler, den der Nutzer so lesen darf (verständlicher deutscher Satz)."""
