# Google Ads Dashboard (aktiv + KPIs)

Ein minimales Dashboard mit:
- Streamlit (UI)
- Google Ads API (Server-seitiger Abruf)

## 1) Voraussetzungen
- Python 3.10+ empfohlen
- Google Ads API Zugriff (Developer Token + OAuth Refresh Token)

## 2) Konfiguration
1. Datei `C:\\google-ads-dashboard\\.env` anlegen (anhand von `.env.example`).
2. `GOOGLE_ADS_CUSTOMER_ID` kann gesetzt werden, falls du unter einem MCC mehrere Accounts hast (alternativ im UI pro Start überschreiben).

## 3) Installation
Im Ordner `C:\\google-ads-dashboard\\`:

```powershell
pip install -r requirements.txt
```

## 4) Start
```powershell
streamlit run app.py
```

## “Real time” Hinweis
Die Google Ads API liefert Daten üblicherweise **mit Verzögerung** (Near‑Realtime). Das Dashboard macht daher ein **Auto‑Refresh (Polling)** (standardmäßig 60s), zeigt aber nicht garantiert Sekunden‑genau “live” Werte.

## Hinweis zur Sicherheit
Füge niemals echte Tokens in den Code ein oder poste sie in Chats. Wenn du Credentials bereits geteilt hast, **widerrufe/revoke** sie bitte (Refresh Token, OAuth Client Secret, Developer Token) und erstelle neue.
