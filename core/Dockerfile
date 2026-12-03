FROM python:3.11-slim

WORKDIR /app
COPY core/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY core/app/ ./app/
# Listener kodas, kurį Deployer perduoda į kuriamą Spot VM
COPY listener/ ./listener_bundle/

RUN chmod -R a+rX /app

# Programa vykdoma be administratoriaus teisių
RUN useradd --create-home phoenix
USER phoenix

# Celery darbininkas
CMD ["celery", "-A", "app.celery_app", "worker", "--loglevel=INFO", "--concurrency=4", "-O", "fair"]
