FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Never run as root inside the container.
RUN useradd --create-home --uid 1000 app
USER app
EXPOSE 8000
# ONE worker on purpose: junction actors + timers live in process memory (NOTES C18).
# Graceful-shutdown timeout: open SSE streams never end by themselves; without it a stop would hang
# until Docker kills the process (and the clean actor/pool shutdown would never run).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", \
     "--timeout-graceful-shutdown", "5"]
