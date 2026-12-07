# OpenViking Super Memory for Breezell

Recall project memories before a chat turn and send the completed user message and visible reply to OpenViking. Install this VSIX from **Box → Plugins → Install from file** and sign in to Breezell. Grant chat interception and reading for automatic recall and capture. Grant agent tools for `ov_memories_recall`.

When the lead delegates work, the plugin prompts it to pass relevant memories in the task instructions. A child can use those facts even when Breezell withholds the recall tool. Messages typed directly into a subagent tab use the normal recall and capture flow. Autonomous delegated turns are excluded from automatic capture.

The default endpoint is `http://127.0.0.1:19433`. Use the command palette to check the connection or save a note. The plugin works in local folders. Content is sent to the selected OpenViking service when the plugin is active.
