import os
import subprocess
import datetime
import json
import asyncio
from typing import List, Optional
from pathlib import Path
from fastapi import FastAPI, BackgroundTasks, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.jobstores.memory import MemoryJobStore

# Resolve scanner path relative to this file (project root)
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SCANNER_PATH = str(PROJECT_ROOT / "stock_scanner.py")

app = FastAPI(title="Stock Market Scanner Dashboard")

# Enable CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Scheduler
jobstores = {
    'default': MemoryJobStore()
}
scheduler = AsyncIOScheduler(jobstores=jobstores)

LOG_FILE = str(PROJECT_ROOT / "scanner_run.log")
running_process = None

# Available symbol files
SYMBOL_FILES = {
    "nse_nifty50": {"path": "symbols/nse_nifty50.json", "label": "NSE - NIFTY 50", "exchange": "NSE"},
    "us_top50": {"path": "symbols/us_top50.json", "label": "US - Top 50", "exchange": "NASDAQ"},
}

class ScanRequest(BaseModel):
    symbols_file: str = "nse_nifty50"
    timeframes: List[str] = ["1h", "4h", "1d"]
    data_source: str = "tradingview"  # 'tradingview' or 'yahoo'
    schedule_time: Optional[str] = None

async def run_scanner(symbols_file: str, timeframes: List[str], data_source: str = "tradingview"):
    """Executes the stock scanner script using asyncio."""
    global running_process

    file_info = SYMBOL_FILES.get(symbols_file)
    if not file_info:
        return

    tf_str = ",".join(timeframes)
    cmd = [
        "python3", SCANNER_PATH,
        "--exchange", file_info["exchange"],
        "--symbols-file", file_info["path"],
        "--timeframes", tf_str,
        "--source", data_source,
    ]

    with open(LOG_FILE, "a") as log:
        log.write(f"\n🔄 SCAN IN PROGRESS - Started: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        log.write(f"Parameters: File={file_info['label']}, Timeframes={tf_str}\n")
        log.flush()

        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=log,
                stderr=log
            )
            running_process = process
            await process.wait()
            log.write(f"\n✅ SCAN COMPLETED - Finished: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        except Exception as e:
            log.write(f"\n❌ ERROR: Scan failed with exception: {str(e)}\n")
        finally:
            running_process = None
            log.flush()

@app.on_event("startup")
async def startup_event():
    scheduler.start()

@app.post("/scan")
async def trigger_scan(request: ScanRequest, background_tasks: BackgroundTasks):
    if request.schedule_time:
        try:
            run_at = datetime.datetime.fromisoformat(request.schedule_time)
            if run_at < datetime.datetime.now():
                raise HTTPException(status_code=400, detail="Schedule time must be in the future")

            job_id = f"scan_{int(run_at.timestamp())}"
            scheduler.add_job(
                run_scanner,
                'date',
                run_date=run_at,
                args=[request.symbols_file, request.timeframes, request.data_source],
                id=job_id
            )
            return {"status": "scheduled", "job_id": job_id, "run_at": str(run_at)}
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date format")
    else:
        background_tasks.add_task(run_scanner, request.symbols_file, request.timeframes, request.data_source)
        return {"status": "started"}

@app.get("/results")
async def get_results():
    """Fetches the latest scan results from scan_results.json."""
    results_file = PROJECT_ROOT / "scan_results.json"
    if not results_file.exists():
        return {"results": [], "scan_time": None}

    try:
        with open(results_file, "r") as f:
            data = json.load(f)

        results = []
        for s in data.get("signals", []):
            results.append({
                "Stock Name": s.get("name", s.get("symbol", "")),
                "Symbol": s.get("symbol", ""),
                "Exchange": s.get("exchange", ""),
                "Timeperiod": s.get("timeframe", ""),
                "Signal": s.get("signal_type", ""),
                "Angle": s.get("angle", 0),
                "Daily Change": s.get("daily_change", 0),
                "Timestamp": s.get("timestamp", ""),
                "Price": s.get("price", 0),
                "Volume": s.get("volume", 0),
            })

        return {"results": results, "scan_time": data.get("scan_time")}
    except Exception as e:
        print(f"Error reading scan_results.json: {e}")
        return {"results": [], "scan_time": None}

@app.post("/clear-logs")
async def clear_logs():
    try:
        with open(LOG_FILE, "w") as f:
            f.write(f"--- Logs cleared at {datetime.datetime.now()} ---\n")
        return {"status": "success", "message": "Logs cleared"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/logs")
async def get_logs():
    if not os.path.exists(LOG_FILE):
        return {"logs": "No logs available."}
    with open(LOG_FILE, "r") as f:
        return {"logs": f.read()[-5000:]}

@app.get("/config")
async def get_config():
    return {
        "available_timeframes": ["1m", "5m", "15m", "30m", "1h", "1d", "1w", "1M"],
        "symbol_files": {k: v["label"] for k, v in SYMBOL_FILES.items()}
    }

@app.get("/status")
async def get_status():
    jobs = []
    for job in scheduler.get_jobs():
        symbols_file = job.args[0] if len(job.args) > 0 else "unknown"
        timeframes = job.args[1] if len(job.args) > 1 else []

        jobs.append({
            "id": job.id,
            "next_run_time": str(job.next_run_time),
            "symbols_file": symbols_file,
            "timeframes": timeframes,
        })
    return {
        "jobs": jobs,
        "scan_running": running_process is not None
    }

@app.post("/cancel-job/{job_id}")
async def cancel_job(job_id: str):
    try:
        scheduler.remove_job(job_id)
        return {"status": "success", "message": f"Job {job_id} cancelled"}
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Job not found: {str(e)}")

@app.post("/stop-scan")
async def stop_scan():
    global running_process
    if running_process is None:
        raise HTTPException(status_code=404, detail="No scan is currently running")

    try:
        running_process.terminate()
        await asyncio.sleep(1)
        if running_process.returncode is None:
            running_process.kill()

        with open(LOG_FILE, "a") as log:
            log.write(f"\n⚠️ SCAN STOPPED - User requested stop at {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")

        running_process = None
        return {"status": "stopped", "message": "Scan stopped successfully"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to stop scan: {str(e)}")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
