#!/usr/bin/env bash

docker run --rm -p 8000:8000 \
    -v /Users/caseysm/Work/Code/cave-diver/config_minnie:/app/config:ro \
    -v ~/.cloudvolume/secrets:/app/.cloudvolume/secrets:ro \
    -v ~/.config/gcloud:/app/.config/gcloud:ro \
    --env-file microns.env \
    --name cdv \
    ceesem/cdv:dev
