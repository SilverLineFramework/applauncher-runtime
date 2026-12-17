# Programs written for this container run on its Python, so Dependabot proposes patches only.
FROM python:3.12.16
WORKDIR /tmp
COPY requirements.txt .
RUN pip install -r requirements.txt 
COPY VERSION .
# fail rather than move any of the pinned versions
RUN pip install -c requirements.txt "arena-py==$(cat VERSION)"

WORKDIR /usr/src/app
COPY entrypoint.sh /
