#!/usr/bin/env python3
"""
Offline test of the S3 check of the backup settings (management/backup.py,
list_target_files, B227) -- python3 stdlib only, no box and no S3 account.
Stand-ins for boto3 and botocore record how the client is made and raise
the errors of the real libraries:

  * the region that the control panel stores in the target's username part
    goes to boto3 (region_name), none when the field is empty; the access
    keys only when one was entered; short timeouts;
  * the server's answer (ClientError), missing credentials, an endpoint that
    cannot be reached, any other error of botocore and a ValueError of
    boto3 (a bad endpoint) all become a ValueError with a message;
  * saving the settings (backup_set_custom) returns that message instead of
    raising (which was an internal server error of the control panel), and
    writes nothing.

  tests/fork/backup-s3.py

Exit code: 0 = all cases pass, 1 = a case failed (printed).
"""

import json
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
MGMT = os.path.abspath(os.path.join(HERE, "..", "..", "management"))
sys.path.insert(0, MGMT)


class Anything(types.ModuleType):
	def __getattr__(self, name):
		if name.startswith("__"):
			raise AttributeError(name)
		return Anything(name)

	def __call__(self, *a, **k):
		return None


rtyaml = types.ModuleType("rtyaml")
rtyaml.load = lambda text: json.loads(text)
rtyaml.dump = lambda obj: json.dumps(obj, indent=1) + "\n"
sys.modules["rtyaml"] = rtyaml
for name in ("dateutil", "dateutil.parser", "dateutil.relativedelta", "dateutil.tz", "exclusiveprocess"):
	sys.modules[name] = Anything(name)

# botocore's exception tree, as far as the check uses it.
exc = types.ModuleType("botocore.exceptions")


class BotoCoreError(Exception):
	pass


class ClientError(Exception):  # botocore's ClientError is no BotoCoreError
	pass


class NoCredentialsError(BotoCoreError):
	pass


class EndpointConnectionError(BotoCoreError):
	pass


class ReadTimeoutError(BotoCoreError):
	pass


for c in (BotoCoreError, ClientError, NoCredentialsError, EndpointConnectionError, ReadTimeoutError):
	setattr(exc, c.__name__, c)
botocore = types.ModuleType("botocore")
botocore.exceptions = exc
config_mod = types.ModuleType("botocore.config")


class Config:
	def __init__(self, **kw):
		self.kw = kw


config_mod.Config = Config
botocore.config = config_mod
sys.modules.update({"botocore": botocore, "botocore.exceptions": exc, "botocore.config": config_mod})

CALLS = []
BEHAVIOUR = {}


class FakeClient:
	def list_objects_v2(self, Bucket, Prefix):
		CALLS[-1]["list"] = (Bucket, Prefix)
		err = BEHAVIOUR.get("list")
		if err:
			raise err
		return BEHAVIOUR.get("response", {})


def client(service, **kw):
	CALLS.append({"service": service, "kw": kw})
	err = BEHAVIOUR.get("client")
	if err:
		raise err
	return FakeClient()


boto3 = types.ModuleType("boto3")
boto3.client = client
boto3.s3 = types.ModuleType("boto3.s3")
sys.modules.update({"boto3": boto3, "boto3.s3": boto3.s3})

import utils  # noqa: E402
utils.ROOT_DIR_OWNER = os.getuid()
import backup  # noqa: E402

FAILED = []


def check(name, cond, detail=""):
	print("%s %s%s" % ("PASS" if cond else "FAIL", name, (": " + detail) if detail and not cond else ""))
	if not cond:
		FAILED.append(name)


def run(target, user="KEY", pw="SECRET", **behaviour):
	CALLS.clear()
	BEHAVIOUR.clear()
	BEHAVIOUR.update(behaviour)
	try:
		return "ok", backup.list_target_files({"target": target, "target_user": user, "target_pass": pw})
	except ValueError as e:
		return "msg", str(e)
	except Exception as e:  # what the control panel showed as an internal server error
		return "500", type(e).__name__


ZONE = "s3://ch-gva-2@sos-ch-gva-2.exo.io/backups/box"

kind, got = run(ZONE, response={"Contents": [{"Key": "box/duplicity-full.vol1.difftar.gpg", "Size": 7}]})
kw = CALLS[0]["kw"] if CALLS else {}
check("a listing works; the prefix is cut off", kind == "ok" and got == [("duplicity-full.vol1.difftar.gpg", 7)], repr(got))
check("the region goes to boto3", kw.get("region_name") == "ch-gva-2", repr(kw))
check("endpoint, bucket and prefix", kw.get("endpoint_url") == "https://sos-ch-gva-2.exo.io"
	and CALLS[0].get("list") == ("backups", "box/"), repr(CALLS))
check("the keys go to boto3", kw.get("aws_access_key_id") == "KEY" and kw.get("aws_secret_access_key") == "SECRET", repr(kw))
cfg = kw.get("config")
check("short timeouts", cfg is not None and cfg.kw.get("connect_timeout") == 10 and cfg.kw.get("read_timeout") == 30, repr(cfg and cfg.kw))

kind, got = run("s3://s3.example.com/backups", response={})
kw = CALLS[0]["kw"] if CALLS else {}
check("no region field: no region_name; an empty bucket lists nothing", kind == "ok" and got == [] and "region_name" not in kw, repr((kind, got, kw)))

run(ZONE, user="", pw="")
kw = CALLS[0]["kw"] if CALLS else {}
check("no keys entered: none passed (boto3's own credentials)", "aws_access_key_id" not in kw and "aws_secret_access_key" not in kw, repr(kw))

cases = [
	("the server's answer", dict(list=ClientError("An error occurred (InvalidAccessKeyId)")), "InvalidAccessKeyId"),
	("no credentials", dict(list=NoCredentialsError("Unable to locate credentials")), "Enter the S3 access key and secret key."),
	("endpoint not reachable", dict(list=EndpointConnectionError("Could not connect")), "cannot be reached"),
	("another error of botocore (a timeout)", dict(list=ReadTimeoutError("Read timeout")), "S3 error: Read timeout"),
	("a bad endpoint (ValueError of boto3)", dict(client=ValueError("Invalid endpoint: https://")), "S3 error: Invalid endpoint"),
]
for name, behaviour, want in cases:
	kind, got = run(ZONE, **behaviour)
	check(name + ": a message, no internal server error", kind == "msg" and want in got, repr((kind, got)))

kind, got = run("s3://ch-gva-2@sos-ch-gva-2.exo.io/")
check("no bucket: the message, boto3 not called", kind == "msg" and got == "Enter an S3 bucket name." and not CALLS, repr((kind, got)))

with tempfile.TemporaryDirectory() as tmp:
	env = {"STORAGE_ROOT": tmp}
	BEHAVIOUR.clear()
	BEHAVIOUR["list"] = NoCredentialsError("Unable to locate credentials")
	try:
		r = backup.backup_set_custom(env, ZONE, "", "", "3")
	except Exception as e:
		r = "raised " + type(e).__name__
	check("saving returns the message", r == "Enter the S3 access key and secret key.", repr(r))
	check("saving writes nothing then", not os.path.exists(os.path.join(tmp, "backup", "custom.yaml")))

if FAILED:
	print("%d case(s) failed" % len(FAILED))
	sys.exit(1)
print("all cases passed")
