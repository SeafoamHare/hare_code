#!/usr/bin/env bash
# Open the PR that deploys a released image on AKS (docs/design/cloud-native-phase4.md 3.3),
# run by .github/workflows/release.yml in a checkout of main. Merging it is the deployment:
# Argo CD does the rest.
#
# There is one branch, written again from main each time, so there is at most one such PR:
# a newer release takes the place of one that was not merged yet.
#
# Needs: IMAGE, TAG, DIGEST, GITHUB_REPOSITORY, and GH_TOKEN, the workflow's GITHUB_TOKEN with
# contents and pull-requests write. The PR's checks wait for "Approve workflows to run" (M23).
set -euo pipefail

: "${IMAGE:?}" "${TAG:?}" "${DIGEST:?}" "${GITHUB_REPOSITORY:?}"
cd "$(dirname "$0")/.."

VALUES=deploy/envs/aks/hare-core.yaml
BRANCH=bot/aks-digest
# The account GITHUB_TOKEN acts as; the number is its user id, which links the commit to it.
BOT_NAME="github-actions[bot]"
BOT_EMAIL="41898282+github-actions[bot]@users.noreply.github.com"

[[ "$TAG" =~ ^sha-[0-9a-f]{7}$ ]] || { echo "Not a release tag: '$TAG'" >&2; exit 1; }
[[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "Not a digest: '$DIGEST'" >&2; exit 1; }

# The tag in the comment says which commit the digest is; nothing reads it but this script.
line='^  digest: (sha256:[0-9a-f]{64}) # (sha-[0-9a-f]{7})$'
if [[ "$(grep -cE "$line" "$VALUES")" != 1 ]]; then
    echo "$VALUES must have exactly one line '  digest: sha256:... # sha-...'." >&2
    exit 1
fi
old_digest="$(sed -nE "s/$line/\1/p" "$VALUES")"
old_tag="$(sed -nE "s/$line/\2/p" "$VALUES")"
if [[ "$old_digest" == "$DIGEST" ]]; then
    echo "main already deploys $DIGEST; no PR needed."
    exit 0
fi

git switch -q -C "$BRANCH"
sed -E "s/$line/  digest: $DIGEST # $TAG/" "$VALUES" >"$VALUES.new"
mv "$VALUES.new" "$VALUES"

title="chore: deploy hare-core $TAG on AKS"
git -c user.name="$BOT_NAME" -c user.email="$BOT_EMAIL" \
    commit -q -m "$title" -- "$VALUES"
git push -q --force origin "$BRANCH"

repo_url="https://github.com/$GITHUB_REPOSITORY"
body="## Summary

AKS 上的 hare-core 從 \`$old_tag\` 換成 \`$TAG\`。**合併就是部署**：Argo CD 會在幾分鐘內換掉 Pod，連線中的 client 會斷線，之後用 \`--resume\` 接回。

- 這次上線的改動：[\`$old_tag\`...\`$TAG\`]($repo_url/compare/${old_tag#sha-}...${TAG#sha-})
- 映像：\`$IMAGE@$DIGEST\`（已通過 Trivy）

## 怎麼合併

必要檢查不會自己開始：先按這個 PR 下方的 **Approve workflows to run**，等檢查通過再合併。

## Risk & rollback

回滾：revert 這個 PR 並合併，Argo CD 會把 \`$old_tag\` 部署回去。

由 \`release.yml\` 自動開啟。合併之前若有更新的映像，這個 PR 會直接改成新的版本，檢查也要重新按一次。"

# `gh api`, not `gh pr edit`, which also reads projects, and this token may not.
number="$(gh api "repos/$GITHUB_REPOSITORY/pulls?state=open&base=main&head=${GITHUB_REPOSITORY%%/*}:$BRANCH" \
    --jq '.[0].number // empty')"
if [[ -n "$number" ]]; then
    gh api -X PATCH "repos/$GITHUB_REPOSITORY/pulls/$number" \
        -f title="$title" -f body="$body" --jq '"Updated " + .html_url'
else
    gh api -X POST "repos/$GITHUB_REPOSITORY/pulls" -f base=main -f head="$BRANCH" \
        -f title="$title" -f body="$body" --jq '"Opened " + .html_url'
fi
