from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from fastapi import FastAPI

load_dotenv()

from agent import process_email  # noqa: E402
from google_services import (  # noqa: E402
    get_or_create_processed_label,
    get_message,
    get_services,
    list_unprocessed_messages,
    mark_processed,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("email-agent")

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "60"))
MAX_EMAILS = int(os.getenv("MAX_EMAILS_PER_RUN", "10"))

scheduler = BackgroundScheduler()


def run_agent_once() -> dict:
    gmail, calendar = get_services()
    label_id = get_or_create_processed_label(gmail)
    ids = list_unprocessed_messages(gmail, MAX_EMAILS)

    results = []
    for message_id in ids:
        try:
            email = get_message(gmail, message_id)
            result = process_email(email, calendar)
            results.append(
                {
                    "message_id": message_id,
                    "subject": email.get("subject", ""),
                    "result": result,
                }
            )
            mark_processed(gmail, message_id, label_id)
            logger.info("Processed: %s", email.get("subject", ""))
        except Exception as exc:
            logger.exception("Failed message %s", message_id)
            results.append({"message_id": message_id, "error": str(exc)})

    return {"processed": len(results), "results": results}


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not scheduler.running:
        scheduler.add_job(
            run_agent_once,
            "interval",
            seconds=POLL_SECONDS,
            id="email-agent-poll",
            replace_existing=True,
            max_instances=1,
        )
        scheduler.start()
    yield
    if scheduler.running:
        scheduler.shutdown(wait=False)


app = FastAPI(title="Email AI Agent", lifespan=lifespan)


@app.get("/")
def root():
    return {
        "name": "Email AI Agent",
        "status": "running",
        "poll_seconds": POLL_SECONDS,
        "auto_execute": os.getenv("AUTO_EXECUTE", "false"),
    }


@app.post("/run")
def run_now():
    return run_agent_once()
