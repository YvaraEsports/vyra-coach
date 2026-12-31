"""TeamSpeak-Anbindung: Yvara AI geht als eigener Teilnehmer auf einen TeamSpeak-3- oder TeamSpeak-6-Server.

  crypto.py  – Schlüsselaustausch, Verschlüsselung (EAX), Identität
  quicklz.py – Entpacker für komprimierte Server-Nachrichten
  client.py  – UDP-Verbindung, Befehle, Teilnehmer- und Channelliste, Sprachpakete
  audio.py   – Opus <-> Ton (über PyAV, das faster-whisper ohnehin mitbringt)
  stream.py  – Bildschirmübertragungen aus TeamSpeak 6 anschauen (WebRTC)
  bot.py     – verbindet das alles mit dem Coach

Der TeamSpeak-Client muss dafür nicht laufen. Grundlage ist die offene Protokoll-Beschreibung
https://github.com/ReSpeak/tsdeclarations (ts3protocol.md); Teile des Ablaufs (Streams, Lizenz-Blöcke) folgen den
MIT-lizenzierten Projekten teamspeak-js und teamspeak-go von HoneyBBQ.
"""
