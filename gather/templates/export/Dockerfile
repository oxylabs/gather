FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# .dockerignore keeps .env*, output/ and virtualenvs out of the image; pass credentials at run time.
COPY . .
ENTRYPOINT ["python", "run.py"]
CMD []
