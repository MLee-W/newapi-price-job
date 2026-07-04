FROM python:3.13-slim

WORKDIR /app

COPY app.py README.md ./
COPY docs ./docs

ENV HOST=0.0.0.0
ENV PORT=8000
ENV DATA_DIR=/app/data

EXPOSE 8000

CMD ["python", "app.py"]
