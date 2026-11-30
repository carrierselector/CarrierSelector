#!/usr/bin/env bash
# Проверка доказательств ARM-тестов для релизного гейта.
#
# Скрипт только читает GitHub API и не перезапускает, не отменяет и не
# создаёт ничего. Он пропускает релиз лишь в двух случаях:
#   1) ARM-прогон на этом же коммите завершился успехом;
#   2) задание было отменено ДО получения раннера по ёмкости GitHub:
#      у задания нет ни одного шага, а аннотация содержит точный текст
#      "The job was not acquired by Runner of type hosted".
# Любая выполненная и упавшая проверка, ручная отмена, неподдерживаемая
# конфигурация раннера, чужой коммит или отсутствие доказательств в
# отведённое время — это провал гейта, а не тихий пропуск.
#
# Переменные: GH_REPO, RELEASE_SHA, ARM_WORKFLOW (по умолчанию
# arm-tests.yml), ARM_WAIT_SECONDS (1500), ARM_POLL_SECONDS (30),
# GH_BIN (gh), GITHUB_STEP_SUMMARY (необязательно).
set -euo pipefail

repo=${GH_REPO:?GH_REPO is required}
sha=${RELEASE_SHA:?RELEASE_SHA is required}
workflow=${ARM_WORKFLOW:-arm-tests.yml}
wait_seconds=${ARM_WAIT_SECONDS:-1500}
poll_seconds=${ARM_POLL_SECONDS:-30}
gh_bin=${GH_BIN:-gh}
summary=${GITHUB_STEP_SUMMARY:-}
# Защита от бессмысленной настройки: опрос должен укладываться в лимит.
[[ "$poll_seconds" =~ ^[0-9]+$ && "$wait_seconds" =~ ^[0-9]+$ ]] || {
  echo 'ARM verifier: ARM_WAIT_SECONDS/ARM_POLL_SECONDS must be integers' >&2; exit 1;
}

die() { echo "ARM verifier: $*" >&2; exit 1; }

api() { "$gh_bin" api "$@"; }

# Печатает "<id> <status> <conclusion|-> <url>" самого свежего прогона
# указанного workflow на нужном коммите. Пусто, если прогона ещё нет.
latest_run() {
  api "repos/$repo/actions/workflows/$workflow/runs?head_sha=$sha&per_page=50" |
    python3 -c '
import json, sys
want = sys.argv[1]
data = json.load(sys.stdin)
runs = [r for r in data.get("workflow_runs") or []
        if r.get("head_sha") == want and r.get("event") != "pull_request"]
runs.sort(key=lambda r: r.get("created_at") or "", reverse=True)
if runs:
    run = runs[0]
    print(run["id"], run["status"], run.get("conclusion") or "-", run.get("html_url") or "-")
' "$sha"
}

# Печатает по строке на задание: "<id>\t<name>\t<conclusion>\t<steps>".
jobs_of() {
  api "repos/$repo/actions/runs/$1/jobs?per_page=100" |
    python3 -c '
import json, sys
data = json.load(sys.stdin)
for job in data.get("jobs") or []:
    print("\t".join([str(job.get("id")), job.get("name") or "",
                     job.get("conclusion") or "-", str(len(job.get("steps") or [])),
                     str(job.get("runner_id") or 0),
                     ",".join(job.get("labels") or [])]))
'
}

# Печатает по строке на аннотацию check-run: "<level>\t<message>".
annotations_of() {
  api "repos/$repo/check-runs/$1/annotations" |
    python3 -c '
import json, sys
data = json.load(sys.stdin)
for item in data if isinstance(data, list) else []:
    message = (item.get("message") or "").replace("\n", " ")
    print("\t".join([item.get("annotation_level") or "-", message]))
'
}

write_summary() {
  [[ -n "$summary" ]] || return 0
  {
    echo '## ARM tests evidence'
    echo "- commit: \`$sha\`"
    echo "- workflow: \`$workflow\`"
    echo "- run: $url"
    echo "- run conclusion: \`$conclusion\`"
    echo "- assessment: $1"
    if [[ -n ${annotation_text:-} ]]; then
      echo
      echo 'Accepted infrastructure annotation (quoted verbatim):'
      echo '```text'
      printf '%s\n' "$annotation_text"
      echo '```'
    fi
  } >> "$summary"
}

deadline=$((SECONDS + wait_seconds))
run=''
while :; do
  run=$(latest_run)
  [[ -z "$run" ]] || break
  if ((SECONDS >= deadline)); then
    die "ARM evidence unavailable within bound: no $workflow run for $sha after ${wait_seconds}s"
  fi
  echo "ARM verifier: no run for $sha yet, waiting ${poll_seconds}s"
  sleep "$poll_seconds"
done
read -r run_id status conclusion url <<<"$run"

while [[ "$status" != completed ]]; do
  if ((SECONDS >= deadline)); then
    die "ARM evidence unavailable within bound: run $run_id still $status after ${wait_seconds}s"
  fi
  echo "ARM verifier: run $run_id is $status, waiting ${poll_seconds}s"
  sleep "$poll_seconds"
  run=$(latest_run)
  [[ -n "$run" ]] || die "ARM verifier: run for $sha disappeared from the API"
  read -r run_id status conclusion url <<<"$run"
done

case "$conclusion" in
  success)
    jobs=$(jobs_of "$run_id")
    [[ -n "$jobs" ]] || die "ARM run $run_id reports success without jobs; evidence rejected"
    while IFS=$'\t' read -r _ _ job_conclusion steps _runner _labels; do
      [[ "$job_conclusion" == success ]] || die "ARM run $run_id is success but a job is $job_conclusion"
      ((steps > 0)) || die "ARM run $run_id has a successful job with zero executed steps"
    done <<<"$jobs"
    write_summary 'ARM tests executed and passed on this commit'
    echo "ARM verifier: PASS - ARM tests succeeded (run $run_id, $url)"
    exit 0
    ;;
  cancelled)
    die "ARM run $run_id was cancelled at the run level (manual or superseded); this is not infrastructure capacity evidence"
    ;;
esac

# Любой другой исход — разбираем задания: допускается ровно одна отмена
# до получения раннера, подтверждённая точной аннотацией GitHub.
candidate_id=''
candidate_name=''
jobs=$(jobs_of "$run_id")
[[ -n "$jobs" ]] || die "ARM run $run_id has no jobs; evidence rejected"
while IFS=$'\t' read -r job_id job_name job_conclusion steps runner_id labels; do
  case "$job_conclusion" in
    success|skipped) continue ;;
    cancelled)
      ((steps == 0)) || die "ARM job '$job_name' was cancelled after $steps steps: executed tests were interrupted, not infrastructure"
      ((runner_id == 0)) || die "ARM job '$job_name' was cancelled after a runner (id $runner_id) was assigned: not a pre-runner capacity cancellation"
      [[ ",$labels," == *,macos-15,* ]] || die "ARM job '$job_name' has labels '$labels': a macOS arm64 job was expected"
      [[ -z "$candidate_id" ]] || die "ARM run $run_id has more than one cancelled-before-start job"
      candidate_id=$job_id
      candidate_name=$job_name
      ;;
    *)
      die "ARM job '$job_name' concluded '$job_conclusion' after executing $steps steps: real ARM test failure"
      ;;
  esac
done <<<"$jobs"
[[ -n "$candidate_id" ]] || die "ARM run $run_id failed without a cancelled-before-start job; evidence rejected"

annotations=$(annotations_of "$candidate_id")
capacity_text=''
unsupported_text=''
while IFS=$'\t' read -r _ message; do
  [[ -n "$message" ]] || continue
  lower=$(printf '%s' "$message" | tr '[:upper:]' '[:lower:]')
  case "$lower" in
    *'not acquired by runner of type hosted'*) capacity_text=$message ;;
    *'is not supported'*) unsupported_text=$message ;;
  esac
done <<<"$annotations"

if [[ -n "$unsupported_text" ]]; then
  die "ARM job '$candidate_name' was rejected by an unsupported runner configuration, not by capacity: $unsupported_text"
fi

[[ -n "$capacity_text" ]] || die "ARM job '$candidate_name' was cancelled before start without the GitHub capacity annotation; evidence rejected"
annotation_text=$capacity_text
write_summary "ARM tests did not execute: runner acquisition was cancelled by GitHub capacity (tolerated, test result unknown)"
echo "ARM verifier: PASS (tolerated) - '$candidate_name' was cancelled before runner acquisition: $capacity_text"
echo "ARM verifier: raw evidence $url"
