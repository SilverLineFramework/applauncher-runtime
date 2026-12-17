# An exact version, which Dependabot updates monthly. dynaconf does not support Python 3.15 yet.
FROM python:3.14.10

WORKDIR /usr/src/app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD [ "python", "./src/main.py" ]