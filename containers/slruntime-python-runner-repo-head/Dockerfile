# Programs written for this container run on its Python, so Dependabot proposes patches only.
FROM python:3.12.16
WORKDIR /tmp
COPY requirements.txt .
RUN pip install -r requirements.txt 

# intall arena-py from commit pointed by VERSION
RUN git clone https://github.com/arenaxr/arena-py.git
WORKDIR /tmp/arena-py
COPY VERSION .
RUN git checkout $(cat VERSION)
# fail rather than move any of the pinned versions
RUN `which python3` -m pip install -c /tmp/requirements.txt -e .

WORKDIR /usr/src/app
COPY entrypoint.sh /
