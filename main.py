import os
import re
import anthropic
from github import Github, GithubException
from addon import AddOn

SYSTEM_PROMPT = """\
You are an expert developer for DocumentCloud Add-Ons (made by MuckRock).
When given a plain-English description of a desired add-on, you output the complete
source code for a working DocumentCloud Add-On.

## DocumentCloud Add-On structure

Every add-on needs exactly these four files:

### 1. main.py
Subclass AddOn from addon.py (already present in every repo):

```python
from addon import AddOn

class MyAddOn(AddOn):
    def main(self):
        # self.data        — dict of form values from addon.yaml
        # self.documents   — list of selected document IDs (may be empty)
        # self.query       — active search query string (may be empty)
        # self.client      — authenticated DocumentCloud API client
        self.set_message("Starting...")
        self.set_progress(0)
        for doc in self.get_documents():
            # doc.id, doc.title, doc.pages, doc.full_text
            pass
        self.set_progress(100)
        self.set_message("Done!")

if __name__ == "__main__":
    MyAddOn().main()
```

AddOn methods:
- set_progress(0-100)       — update progress bar
- set_message("text")       — status update (max 255 chars)
- get_documents()           — iterator of document objects
- upload_file(file_obj)     — upload a file for the user to download
- send_mail(subject, body)  — send plain-text email to the user
- store_event_data(dict)    — persist JSON between scheduled runs
- load_event_data()         — retrieve persisted JSON

### 2. addon.yaml
JSON Schema in YAML. Example:

```yaml
title: "My Add-On"
description: "One sentence shown above the form."
type: object
documents:
  selected: true   # allow running on selected docs (max 25)
  query: true      # allow running on a search query (unlimited)
properties:
  keyword:
    title: "Search keyword"
    description: "Term to look for."
    type: string
required:
  - keyword
```

Field types: string, number, boolean, array.
Set `documents: false` if the add-on doesn't operate on documents.

### 3. requirements.txt
List pip packages. `documentcloud` is always available; only list extra deps.

### 4. .github/workflows/addon.yaml
Use exactly this template (do not change input names):

```yaml
name: Add-On
on:
  workflow_dispatch:
    inputs:
      documents:
        description: "Serialized list of selected document IDs"
        required: false
      query:
        description: "DocumentCloud search query"
        required: false
      data:
        description: "Serialized add-on form data"
        required: false
      token:
        description: "DC access token"
        required: false
      refresh_token:
        description: "DC refresh token"
        required: false
jobs:
  addon:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v3
      - uses: actions/setup-python@v4
        with:
          python-version: "3.10"
      - name: Install dependencies
        run: pip install -r requirements.txt
      - name: Run add-on
        env:
          DC_TOKEN: ${{ inputs.token }}
          DC_REFRESH_TOKEN: ${{ inputs.refresh_token }}
          DOCUMENTS: ${{ inputs.documents }}
          QUERY: ${{ inputs.query }}
          DATA: ${{ inputs.data }}
        run: python main.py
```

## Output format

Output ONLY the four files, each wrapped in XML tags like this — no prose before
or after, no markdown fences inside the tags:

<file name="main.py">
...full file content...
</file>
<file name="addon.yaml">
...full file content...
</file>
<file name="requirements.txt">
...full file content...
</file>
<file name=".github/workflows/addon.yaml">
...full file content...
</file>
"""

GENERATED_WORKFLOW_README = """\
To activate your new add-on:
1. Go to https://github.com/apps/documentcloud-add-on
2. Click "Configure" and grant access to the {repo_name} repository
3. Your add-on will appear under Browse Add-Ons in DocumentCloud within a few minutes
"""


class AddonCreator(AddOn):
    def main(self):
        addon_name = self.data.get("addon_name", "").strip()
        description = self.data.get("addon_description", "").strip()
        github_token = self.data.get("github_token", "").strip()
        anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY", "")

        if not all([addon_name, description, github_token, anthropic_api_key]):
            self.set_message("Missing required fields or ANTHROPIC_API_KEY secret.")
            return

        self.set_message("Generating addon code with Claude...")
        self.set_progress(10)

        files = self._generate_addon_files(anthropic_api_key, addon_name, description)
        if not files:
            self.set_message("Claude did not return parseable files. Please try again.")
            return

        self.set_message("Creating GitHub repository...")
        self.set_progress(50)

        try:
            repo_url = self._create_github_repo(github_token, addon_name, files)
        except GithubException as exc:
            self.set_message(f"GitHub error: {exc.data.get('message', str(exc))}")
            return

        self.set_progress(100)
        self.set_message(f"Done! {repo_url}")

        activation_instructions = GENERATED_WORKFLOW_README.format(repo_name=addon_name)
        self.send_mail(
            f"Your new DocumentCloud addon '{addon_name}' is ready",
            f"Repository: {repo_url}\n\n{activation_instructions}",
        )

    def _generate_addon_files(self, api_key, addon_name, description):
        client = anthropic.Anthropic(api_key=api_key)
        message = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=8192,
            system=SYSTEM_PROMPT,
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"Create a DocumentCloud add-on named '{addon_name}'.\n\n"
                        f"Description: {description}"
                    ),
                }
            ],
        )
        raw = message.content[0].text
        matches = re.findall(
            r'<file name="(.+?)">(.*?)</file>', raw, re.DOTALL
        )
        return {name: content.strip() for name, content in matches}

    def _create_github_repo(self, token, repo_name, files):
        gh = Github(token)
        user = gh.get_user()
        repo = user.create_repo(
            repo_name,
            description=f"DocumentCloud Add-On: {repo_name}",
            auto_init=False,
            private=False,
        )

        # Build a single commit with all files via the Git Trees API
        blobs = []
        for path, content in files.items():
            blob = repo.create_git_blob(content, "utf-8")
            blobs.append(
                {
                    "path": path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob.sha,
                }
            )

        tree = repo.create_git_tree(blobs)
        commit = repo.create_git_commit(
            message="Initial commit — generated by DocumentCloud Addon Creator",
            tree=tree,
            parents=[],
        )
        repo.create_git_ref(ref="refs/heads/main", sha=commit.sha)
        repo.edit(default_branch="main")

        return repo.html_url


if __name__ == "__main__":
    AddonCreator().main()
