FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py guides.py ./
COPY static ./static
ENV PORT=8080 WORKERS=1 TRUST_PROXY=1
EXPOSE 8080
CMD ["python", "server.py"]
