FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN pip install --no-cache-dir \
    fastapi==0.115.12 \
    uvicorn==0.34.2 \
    redis==5.2.1 \
    rq==2.3.3 \
    requests==2.32.3

COPY helpers.py .
COPY middleware/app.py ./app.py

EXPOSE 3000

CMD ["python", "app.py"]
