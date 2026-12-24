"""The image quickstart: build a Dockerfile, reuse it, run a job on it.

The first run builds the image on a CPU job (a few minutes) and pushes it
to the project's ``generated-images`` registry. Later runs, and the second
``build()`` below, find the same tag and reuse it. Works in the project
``NEBIUS_PROJECT`` as you, with your own token allowed for the push (a
quickstart); a team project pushes as its image-pusher instead
(docs/guides/project-setup.md).

    export NEBIUS_PROJECT=$(nebius config get parent-id)
"""

import os

import nebius_serverless as ns

DOCKERFILE = """\
FROM python:3.12-slim-bookworm
RUN pip install --no-cache-dir requests==2.32.3
"""


def main() -> None:
    """Build (or reuse) the image, then run one CPU job on it."""
    # Your own token may push where the project has no image-pusher.
    ns.login(project=os.environ["NEBIUS_PROJECT"], use_personal_token=True)

    image = ns.Image(dockerfile_string=DOCKERFILE)

    # Builds the first time; returns the reference either way.
    ref = image.build()

    # Same Dockerfile, same tag: nothing is built.
    assert image.build() == ref

    job = ns.Job(
        command=[
            "python",
            "-c",
            "import requests; print(requests.__version__)",
        ],
        image=ref,
        timeout="15m",
    ).create()
    job.wait()
    job.display()


if __name__ == "__main__":
    main()
