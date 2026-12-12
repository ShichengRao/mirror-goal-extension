"""Checked /goal's guard, as a Mirror PreToolUse hook: asks the /goal extension whether a tool call may run.

Mirror's worker runs this before each bash, write, or edit call (hooks/hooks.json), in every approval mode, with the
call as JSON on stdin. The extension, in Mirror's own process, knows the goal and has the model API key, so the check
happens there. This script only carries the question over a Unix socket, and the answer back: nothing printed lets the
call go on to Mirror's own approvals, and a denial's reason goes to the agent. The sockets are in ~/.mirror/checked-goal,
which the extension makes: two folders up from this one, since a hook isn't told the home folder. They can't be in this
folder: Mirror fingerprints an extension's files to know the code you trusted, and refuses one with a socket among them.

With no extension listening, or no goal on, the call goes on at once. Mirror fails the agent's whole turn when a hook
crashes, so every failure here ends in exit 0: the extension notices a call it was never asked about, and says so.

Standard library only. It runs in the sockets' folder, on the Python that Mirror itself runs on, which the extension
links there.
"""

import json
import os
import select
import socket
import stat
import sys
import time

CLAIM_S = 5.0  # For each running Mirror to say whether the call is one of its own.
ANSWER_S = 570.0  # For the answer. Under the hook's own 600 s, where Mirror would fail the turn.
SEND_S = 2.0
STOPPED = ('Not run: the independent check stopped before it could answer. Run the call again if you still need it; it '
           'will be checked again.')


def connect(folder, request):
  """A connection to each Mirror process listening in `folder`, with the request sent."""
  peers = []
  try:
    info = os.lstat(folder)
    names = sorted(name for name in os.listdir(folder) if name.endswith('.sock'))
  except OSError:
    return peers
  if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
    return peers  # Someone else could be listening there.
  for name in names:
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    peer.settimeout(SEND_S)
    try:
      peer.connect(os.path.join(folder, name))
      peer.sendall(b'%d\n' % len(request) + request)
      peers.append(peer)
    except OSError:  # Left behind by a Mirror that's gone, or one that's suspended.
      peer.close()
  return peers


def ask(folder, request, claim_s=CLAIM_S, answer_s=ANSWER_S):
  """The reason not to run the call, or None.

  Each Mirror answers in lines: first whose call it is ("mine", "maybe", "no"), then, unless "no", {"deny": reason} or
  {"deny": null}. Its own Mirror's answer is the one that counts. A call none of them knows (a subagent's, say) is
  checked by each that has a goal on in the same folder, and any denial counts."""
  peers = {peer: {'read': b'', 'claim': None, 'answer': None} for peer in connect(folder, request)}
  started = time.monotonic()
  stopped = False
  denials = []
  while peers:
    own = [peer for peer in peers if peers[peer]['claim'] == 'mine']
    waited = time.monotonic() - started
    if own:
      keep, denials, stopped = own[:1], [], False
    elif waited > claim_s:  # One that hasn't said by now is suspended.
      keep = [peer for peer in peers if peers[peer]['claim']]
    else:
      keep = list(peers)
    for peer in [peer for peer in peers if peer not in keep]:
      del peers[peer]
      peer.close()  # It stops its check, if it had begun one.
    if not peers:
      break
    if waited > answer_s:
      stopped = stopped or bool(peers)
      break
    claimed = all(state['claim'] for state in peers.values())
    ready, _, _ = select.select(list(peers), [], [], answer_s - waited if claimed else max(0.0, claim_s - waited) + 0.01)
    for peer in ready:
      state = peers[peer]
      try:
        data = peer.recv(65536)
      except OSError:
        data = b''
      state['read'] += data
      *lines, state['read'] = state['read'].split(b'\n')
      for line in lines:
        message = json.loads(line.decode())
        if state['claim'] is None:
          state['claim'] = message['claim']
        else:
          state['answer'] = message
      if state['answer'] is not None:
        if state['claim'] == 'mine':
          return state['answer']['deny']
        if state['answer']['deny']:
          denials.append(state['answer']['deny'])
      elif not data and state['claim'] in ('mine', 'maybe'):
        stopped = True  # It took the call on, and went away without an answer.
      if not data or state['answer'] is not None or state['claim'] == 'no':
        del peers[peer]
        peer.close()
  return denials[0] if denials else STOPPED if stopped else None


def main():
  request = sys.stdin.buffer.read()
  reason = ask('.', request)
  if reason:
    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                             'permissionDecisionReason': str(reason)[:16000]}}))


if __name__ == '__main__':
  main()
