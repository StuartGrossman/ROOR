# Preserve the verified v27 runtime and bundled reproduction archives.
FROM registry.fly.io/wispy-song-231:deployment-01M7BQPBFDR61P3Q201H46WH9D
WORKDIR /app/service/bridge
COPY core/ ./core/
COPY cloud_api.py ./cloud_api.py
CMD ["python", "supervisor.py"]
