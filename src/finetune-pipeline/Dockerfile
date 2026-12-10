# Fine-tuning Pipeline — Cloud Run Job for domain-specific fine-tuning
# Pinned by digest; Dependabot proposes the tag's new digest for review.
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy pipeline code
COPY pipeline.py .

# Run as non-root
USER 1000

ENTRYPOINT ["python", "pipeline.py"]
