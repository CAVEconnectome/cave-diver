#!/usr/bin/env bash

docker run --rm -p 8000:8000 \
    -v /Users/caseysm/Work/Code/cave-diver/config_v1dd:/app/config:ro \
    -v ~/.cloudvolume/secrets:/app/.cloudvolume/secrets:ro \
    -v ~/.config/gcloud:/app/.config/gcloud:ro \
    --env-file v1dd.env \
    --name cdv \
    ceesem/cdv:dev
