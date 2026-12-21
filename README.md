# AI Sales Agent

A voice-based AI sales platform built for a hackathon. The agent (Alex) calls customers, pitches products, handles objections, and logs every conversation to a dashboard — all in real time.

**Live demo:** https://ai-sales-agent-delta.vercel.app  
**API:** https://ai-sales-agent-production-5a92.up.railway.app/docs

---

## Pipeline

```
Customer speaks → Groq Whisper (ASR) → Llama 3.3 70B (LLM) → gTTS (TTS) → Agent speaks
```

Every turn of the conversation goes through this pipeline in under 3 seconds. The LLM receives the full conversation history on each turn so the agent maintains context throughout the call.

For phone calls, the same LLM pipeline runs through Twilio — Twilio handles ASR and TTS natively, and our backend drives the conversation logic via webhooks.

## What it does

- Holds a full voice conversation with a customer using the browser microphone
- Transcribes speech via Groq Whisper, generates replies via Llama 3.3 70B, speaks back via gTTS
- Detects when the customer wants to end the call and auto-generates a summary and outcome classification
- Architected for Twilio outbound calling — webhook routes built, same LLM pipeline runs over phone via Twilio ASR/TTS
- Tracks everything in a dashboard — revenue, conversion rates, call logs, full transcripts
- Manage products, inventory, and a customer CRM from the same interface

## Stack

- **Backend** — Python, FastAPI, MongoDB Atlas, deployed on Railway
- **Frontend** — React, Tailwind CSS, Recharts, deployed on Vercel
- **ASR** — Groq Whisper Large V3 (web) / Twilio Speech Recognition (phone)
- **LLM** — Groq Llama 3.3 70B
- **TTS** — gTTS (web) / Twilio Polly (phone)
- **Phone calls** — Twilio (outbound calling via webhooks)

## Running locally

You need **Python 3.12+**, **Node.js 18+**, a **MongoDB** database (a free MongoDB Atlas cluster works), and a free **Groq API key** from console.groq.com.

**1. Backend** (terminal 1)
```bash
cd backend
python -m venv venv
venv\Scripts\activate            # Windows
# source venv/bin/activate         # macOS / Linux
pip install -r requirements.txt
copy .env.example .env             # Windows  (macOS / Linux: cp .env.example .env)
# edit .env: set GROQ_API_KEY, MONGODB_URL and DB_NAME
python seed.py                     # loads 5 sample products and 4 customers (wipes those collections)
uvicorn main:app --reload --port 8000
```
Check http://localhost:8000/docs opens.

**2. Frontend** (terminal 2)
```bash
cd frontend
npm install
copy .env.example .env             # optional; defaults to http://localhost:8000
npm run dev
```

Open http://localhost:5173. The Agent page records from your microphone, so allow mic access when the browser asks.

**Phone calls (optional).** Twilio needs a public https address for the backend. Run a tunnel such as `cloudflared tunnel --url http://localhost:8000`, put that address in `BASE_URL`, and fill in the three `TWILIO_` values in `backend/.env`.

**Deploying.** Set `VITE_API_URL` to the deployed backend's full https address in the frontend host's environment variables (for example on Vercel), then redeploy.

## Project structure

    sales-ai/
    ├── backend/
    │   ├── agent.py             # Groq conversation + summarization logic
    │   ├── routes/
    │   │   ├── calls.py         # live session management, ASR, TTS
    │   │   ├── twilio_routes.py # outbound phone call webhooks
    │   │   ├── analytics.py     # dashboard data
    │   │   ├── products.py
    │   │   └── customers.py
    │   └── seed.py
    └── frontend/
        └── src/
            ├── pages/
            │   ├── Agent.jsx    # voice call interface
            │   ├── Dashboard.jsx
            │   ├── CallLogs.jsx
            │   ├── Products.jsx
            │   └── Customers.jsx
