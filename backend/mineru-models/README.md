Place pre-downloaded MinerU model files in the directory mounted as
`MINERU_MODELS_HOST_PATH` before starting the workers.

This directory is mounted in the container at:

```text
/opt/mineru-models/
```

For custom MinerU settings, place the 4.x config file at:

```text
${MINERU_MODELS_HOST_PATH}/config.yaml
```

MinerU reads it from:

```text
/opt/mineru-models/config.yaml
```

Model files are intentionally ignored by git.

