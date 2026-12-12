// The folder the panel's own headless `claude -p` runs start in: Ask Claude and the recaps (core.js),
// and the Usage view's Wake (usage.js).
//
// Claude Code reads its working folder when it starts, so these runs get an empty folder of the
// panel's own. Up to 0.47.1 they started in the system temp folder, and each run (one per recap)
// read every session's and every test's temp folders there (12-11: two tests of another project
// failed at random while a run was reading their temp folders).
//
// Nothing else is written here. A session in this folder belongs to no window (window.js), as one
// in the temp folder did, so a run never shows as a row or sounds.
'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');

function headlessDir() { return path.join(os.homedir(), '.claude', 'sessions-panel', 'headless'); }

// The same folder, made if missing. Throws when it can't be made: the caller reports that, since
// starting anywhere else would read that folder instead.
function headlessCwd() {
  const dir = headlessDir();
  fs.mkdirSync(dir, { recursive: true });
  return dir;
}

module.exports = { headlessDir, headlessCwd };
