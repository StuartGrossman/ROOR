FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app/service/bridge
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY interpretation.py archive.py signals.py live_api.py cloud_api.py live_reader.py supervisor.py execution.py exit_guidance.py ./
COPY reproduction_api.py ./
COPY reproductions/ ./reproductions/
COPY worker/ ./worker/
COPY core/ ./core/
CMD ["python", "supervisor.py"]
