FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY garmin_mcp/ garmin_mcp/

USER 1000:1000
CMD ["python", "-m", "garmin_mcp.server"]
