import pytest

from ydbdoc_review_ng.policy_review.agent import finish
from ydbdoc_review_ng.policy_review.github import ReviewGitHub
from ydbdoc_review_ng.policy_review.runtime import summary
from ydbdoc_review_ng.policy_review.types import ReviewDiff, ReviewError

from .test_github import PR, row

pytestmark = pytest.mark.unit
PATH = 'ydb/docs/en/core/test.md'


def report():
    diff = ReviewDiff(PR.head_sha, PR.base_sha, PR.base_sha, {}, [
        {'filename': PATH, 'patch': '@@ -1 +1,2 @@\n-old\n+new\n+next'}])
    return finish(diff, {'summary': 'Two findings.', 'checked': 'Both lines.',
        'gaps': ['Preview unavailable.'], 'findings': [
            {'path': PATH, 'line': 1, 'original': 'new', 'problem': 'Wrong term.',
             'proof': 'Canonical glossary.', 'correction_kind': 'replacement', 'correction': 'fixed'},
            {'path': PATH, 'line': 2, 'original': 'next', 'problem': 'Unclear prerequisite.',
             'proof': 'Linked procedure.', 'correction_kind': 'advice', 'correction': 'Clarify ordering.'},
        ]}, [])


def test_validated_findings_become_inline_suggestions_and_compact_summary():
    result = report()
    comments = result['inline_comments']
    assert [(c['path'], c['line'], c['side']) for c in comments] == [(PATH, 1, 'RIGHT'), (PATH, 2, 'RIGHT')]
    assert '```suggestion\nfixed\n```' in comments[0]['body']
    assert 'Canonical glossary.' in comments[0]['body']
    assert 'suggestion' not in comments[1]['body']
    result.update(cost_rub='12.5', limit_rub='500')
    compact = summary(result)
    assert 'Wrong term.' not in compact and '```suggestion' not in compact
    assert 'Preview unavailable.' in compact and 'Both lines.' in compact
    assert '12.50 RUB' in compact and '2' in compact
    assert 'Wrong term.' in result['markdown']  # Full audit remains available.


def test_publisher_submits_comments_without_approval_or_duplicate_threads():
    writes, existing = [], []
    def api(method, path, payload):
        if path.endswith('/pulls/42'):
            return row()
        if '/comments?' in path:
            return existing
        writes.append((method, path, payload))
        if path.endswith('/reviews'):
            existing.extend({**c, 'commit_id': PR.head_sha,
                             'user': {'login': 'github-actions[bot]'}} for c in payload['comments'])
        return {}
    github = ReviewGitHub(api)
    comments = [{'path': PATH, 'line': 1, 'side': 'RIGHT', 'body': 'Fix the term.'}]
    github.publish(42, PR.head_sha, 'first', 'neutral', comments=comments)
    github.publish(42, PR.head_sha, 'second', 'neutral', comments=comments)
    reviews = [p for _, route, p in writes if route.endswith('/reviews')]
    assert len(reviews) == 2
    assert all(p['event'] == 'COMMENT' and p['commit_id'] == PR.head_sha for p in reviews)
    assert len(reviews[0]['comments']) == 1 and reviews[1]['comments'] == []
    assert 'first' in reviews[0]['body'] and 'second' in reviews[1]['body']
    assert len(existing) == 1
    assert not any('/issues/' in route for _, route, _ in writes)


@pytest.mark.parametrize('login,commit,line', [
    ('attacker', PR.head_sha, 1), ('github-actions[bot]', 'c' * 40, 1),
    ('github-actions[bot]', PR.head_sha, None),
])
def test_foreign_or_outdated_comment_does_not_suppress_new_finding(login, commit, line):
    reviews = []
    comment = {'path': PATH, 'line': 1, 'side': 'RIGHT', 'body': 'Fix.'}
    def api(method, path, payload):
        if path.endswith('/pulls/42'):
            return row()
        if '/comments?' in path:
            return [{**comment, 'body': '<!-- ydbdoc-policy-review:inline:v1 -->\n\nFix.',
                     'user': {'login': login}, 'commit_id': commit, 'line': line}]
        if path.endswith('/reviews'):
            reviews.append(payload)
        return {}
    ReviewGitHub(api).publish(42, PR.head_sha, 'summary', 'neutral', comments=[comment])
    assert len(reviews[0]['comments']) == 1


def test_head_change_during_duplicate_lookup_prevents_review():
    looked_up = False
    writes = []
    def api(method, path, payload):
        nonlocal looked_up
        if path.endswith('/pulls/42'):
            value = row()
            if looked_up:
                value['head']['sha'] = 'c' * 40
            return value
        if '/comments?' in path:
            looked_up = True
            return []
        writes.append(path)
        return {}
    with pytest.raises(ReviewError, match='superseded'):
        ReviewGitHub(api).publish(42, PR.head_sha, 'summary', 'neutral', comments=[
            {'path': PATH, 'line': 1, 'side': 'RIGHT', 'body': 'Fix.'}])
    assert not any(p.endswith('/reviews') for p in writes)


def test_duplicate_lookup_reads_later_pages_and_deduplicates_current_batch():
    pages, reviews = [], []
    comment = {'path': PATH, 'line': 1, 'side': 'RIGHT', 'body': 'Fix.'}
    def api(method, path, payload):
        if path.endswith('/pulls/42'):
            return row()
        if '/comments?' in path:
            pages.append(path)
            if path.endswith('&page=1'):
                return [{'user': {'login': 'other'}}] * 100
            return [{**comment, 'body': '<!-- ydbdoc-policy-review:inline:v1 -->\n\nFix.',
                     'user': {'login': 'github-actions[bot]'}, 'commit_id': PR.head_sha}]
        if path.endswith('/reviews'):
            reviews.append(payload)
        return {}
    ReviewGitHub(api).publish(42, PR.head_sha, 'summary', 'neutral', comments=[
        comment, {'path': PATH, 'line': 2, 'side': 'RIGHT', 'body': 'Another fix.'},
        {'path': PATH, 'line': 2, 'side': 'RIGHT', 'body': 'Another fix.'}])
    assert len(pages) == 2
    assert len(reviews[0]['comments']) == 1 and reviews[0]['comments'][0]['line'] == 2


def test_rejected_inline_review_is_failure_without_silent_issue_comment_fallback():
    routes = []
    def api(method, path, payload):
        if path.endswith('/pulls/42'):
            return row()
        if '/comments?' in path:
            return []
        routes.append(path)
        if path.endswith('/reviews'):
            raise ReviewError('review_github_request_failed')
        return {}
    with pytest.raises(ReviewError, match='review_github_request_failed'):
        ReviewGitHub(api).publish(42, PR.head_sha, 'summary', 'neutral', comments=[
            {'path': PATH, 'line': 1, 'side': 'RIGHT', 'body': 'Fix.'}])
    assert not any('/issues/' in route for route in routes)
