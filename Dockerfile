FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /controller
COPY power/controller.py power/probe.py ./power/
COPY core/power_policy.py ./core/
USER 65534:65534
EXPOSE 8080
CMD ["python", "power/controller.py"]
