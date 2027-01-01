"""Text in EPUB tables reaches the output when extract_tables is on."""

import pytest

from test_epub_nested_duplication import PROSE, _extract, _raw_units

INTRO = 'define your fsm type with this code:'
AFTER = 'The finite-state machine must access the data it manages.'


def _row(line: str, prefix: str = ' ') -> str:
    """One row as Pragmatic Bookshelf writes it, zero-width spaces included."""
    cell = f'<td class="codeline">{line}</td>' if line else '<td class="codeline"/>'
    return f'<tr><td class="codeinfo">\u200b<span class="codeprefix">{prefix}</span></td>{cell}</tr>'


def _listing(*rows: str) -> str:
    return f'<table class="processedcode">{"".join(rows)}</table>'


FSM = _listing(
    _row('\u200b<strong class="kw">func</strong>\u200b (l *fsm) Apply() {', '1: '),
    _row('    \u200b<strong class="kw">return</strong>\u200b nil', '- '),
    _row(''),
    _row('}', '5: '),
)
FSM_TEXT = 'func (l *fsm) Apply() {\n    return nil\n\n}'


def _units(tmp_path, body, **config):
    return _raw_units(tmp_path, body, **{'extract_tables': True, **config})


def _texts(tmp_path, body, **config):
    return [u['text'] for u in _units(tmp_path, body, **config)]


def test_listing_follows_its_introduction(tmp_path):
    """Exact text covers indentation, the blank row, and the left-out line-number cells."""
    units = _units(tmp_path, f'<div><p>{INTRO}</p>{FSM}<p>{AFTER}</p></div>')

    assert [u['text'] for u in units] == [INTRO, FSM_TEXT, AFTER]
    assert [u['paragraph_id'] for u in units] == [1, 2, 3]
    assert (units[1]['source_tag'], units[1]['content_type']) == ('pre', 'code')


def test_listing_dropped_when_option_off(tmp_path):
    body = f'<div><p>{INTRO}</p>{FSM}<p>{AFTER}</p></div>'

    assert _texts(tmp_path, body, extract_tables=False) == [INTRO, AFTER]
    assert [u['text'] for u in _raw_units(tmp_path, body)] == [INTRO, AFTER]


def test_one_line_listing_kept_under_parser_settings(tmp_path):
    texts = _texts(tmp_path, f'<div><p>{INTRO}</p>{_listing(_row("return x"))}</div>',
                   min_paragraph_words=3, min_block_words=10, filter_tiny_chunks='conservative')

    assert texts == [INTRO, 'return x']


def test_indent_in_its_own_text_node_survives(tmp_path):
    """Between two highlighting tags the indent is a whitespace-only node, which the XML parser collapses."""
    line = '<em>def</em>     <strong class="kw">return</strong>         <em>x</em>'

    assert _texts(tmp_path, _listing(_row(line))) == ['def     return         x']


def test_leading_indent_node_survives(tmp_path):
    assert _texts(tmp_path, _listing(_row('if x:'), _row('    <strong>return</strong>'))) == ['if x:\n    return']


def test_codeline_cells_mark_a_listing_without_the_table_class(tmp_path):
    table = f'<table>{_row("a = 1")}{_row("b = 2")}</table>'

    assert _texts(tmp_path, table) == ['a = 1\nb = 2']


@pytest.mark.parametrize('wrapper', [
    '<table><tr><td>{}</td></tr></table>',
    '<dl><dt>Term</dt><dd>{}</dd></dl>',
    '<ol><li><p>' + INTRO + '</p>{}</li></ol>',
])
def test_nested_listing_extracted_once(tmp_path, wrapper):
    texts = _texts(tmp_path, wrapper.format(FSM))

    assert texts.count(FSM_TEXT) == 1
    assert sum('Apply' in t for t in texts) == 1


def test_loose_text_beside_a_listing_is_kept(tmp_path):
    """A list item holding a block contributes only its blocks, so its bare text would vanish."""
    texts = _texts(tmp_path, f'<ol><li>Rewrite <em>this</em> readably: {FSM} Then run it again.</li></ol>')

    assert texts == ['Rewrite this readably:', FSM_TEXT, 'Then run it again.']


def test_data_table_is_not_treated_as_a_listing(tmp_path):
    table = '<table class="simpletable"><tr><td><p>Only the cell paragraph</p></td><td>loose</td></tr></table>'

    assert not [u for u in _units(tmp_path, table) if u['source_tag'] == 'pre']


@pytest.mark.parametrize('strategy', ['rag', 'nlp'])
@pytest.mark.parametrize('code', ['(+ 3 4)', '>>> 4 + 13\n17', 'isbn = "978-1-68050-760-7"'])
def test_numeric_or_isbn_listing_survives_noise_filters(tmp_path, strategy, code):
    """Index and copyright-page rules matched one in ten listings in a real Python book."""
    extractor = _extract(tmp_path, f'<p>{INTRO}</p>{_listing(*map(_row, code.splitlines()))}<p>{AFTER}</p>',
                         extract_tables=True, filter_tiny_chunks='conservative', chunking_strategy=strategy)

    assert any(code in chunk.text for chunk in extractor.chunks)


def _table(*rows, caption='', head=()):
    def tr(cells, tag):
        return '<tr>' + ''.join(f'<{tag}>{c}</{tag}>' for c in cells) + '</tr>'
    return ('<table>' + (f'<caption>{caption}</caption>' if caption else '')
            + (f'<thead>{tr(head, "th")}</thead>' if head else '')
            + ''.join(tr(r, 'td') for r in rows) + '</table>')


def _parser_chunks(tmp_path, body, **config):
    """Chunks under the settings the library's parser uses."""
    settings = dict(extract_tables=True, min_paragraph_words=3, min_block_words=10, chunking_strategy='rag',
                    min_chunk_words=100, max_chunk_words=500, filter_tiny_chunks='conservative',
                    detect_visual_headings=True, detect_front_matter=True, detect_references=True)
    return [c.to_dict() for c in _extract(tmp_path, body, **{**settings, **config}).chunks]


def _table_chunks(tmp_path, body, **config):
    return [c for c in _parser_chunks(tmp_path, body, **config) if c['content_type'] == 'table']


REPLY = _table(('Downlink format', 'DF', '1–5', '5'), ('Capability', 'CA', '6–8', '3'),
               caption='Table 12.1: All-call reply', head=('<strong>FIELD</strong>', '', 'MSG', 'BITS'))
REPLY_TEXT = ('Table 12.1: All-call reply\nFIELD | | MSG | BITS\n'
              'Downlink format | DF | 1–5 | 5\nCapability | CA | 6–8 | 3')


def test_reference_table_becomes_its_own_chunk(tmp_path):
    chunks = _parser_chunks(tmp_path, f'<p>{INTRO}</p><h2>Reply</h2><p>{PROSE}</p>{REPLY}<h2>Next</h2><p>{AFTER}</p>')

    assert [c['text'].replace('|  |', '| |') for c in chunks] == [INTRO, PROSE, REPLY_TEXT, AFTER]
    table = chunks[2]
    assert (table['paragraph_id'], table['source_tag']) == (2, 'table')
    assert table['heading_path'] == chunks[1]['heading_path'] != chunks[3]['heading_path']


def test_caption_in_the_preceding_paragraph(tmp_path):
    """Manning and others put the caption in a paragraph above the table instead of a <caption>."""
    table = _table(('alpha', 'one two three four'), ('beta', 'five six seven eight'))

    [chunk] = _table_chunks(tmp_path, f'<p>Table 1.1 How they compare</p>{table}')
    assert chunk['text'].splitlines()[0] == 'Table 1.1 How they compare'
    [chunk] = _table_chunks(tmp_path, f'<p>{PROSE}</p>{table}')
    assert chunk['text'].splitlines()[0] == 'alpha | one two three four'


def test_cells_holding_short_paragraphs(tmp_path):
    rows = [('<p>Maximum payload size</p>', '<p>56</p>'), ('<p>Number of message fields</p>', '<p>4</p>'),
            ('<p>Downlink format number</p>', '<p>11</p>')]

    [chunk] = _table_chunks(tmp_path, f'<p>{PROSE}</p>{_table(*rows)}')
    assert chunk['text'] == 'Maximum payload size | 56\nNumber of message fields | 4\nDownlink format number | 11'


def test_equation_layout_table_ignored(tmp_path):
    assert not _table_chunks(tmp_path, f'<p>{PROSE}</p>{_table(("<img src=%s/>" % chr(34) * 2, "(7.130)"))}')


@pytest.mark.parametrize('body', [
    f'<figure>{REPLY}</figure>',
    _table(*[('<p>Every cell here is long enough</p>', '<p>so none of them is dropped</p>')] * 2),
    f'<div class="note">{REPLY}</div>',
], ids=['figure', 'long-cells', 'denied-class'])
def test_no_chunk_when_no_text_is_lost(tmp_path, body):
    assert not _table_chunks(tmp_path, f'<p>{PROSE}</p>{body}')


def test_nested_table_text_appears_once(tmp_path):
    inner = _table(('inner left', 'inner right'), ('more left', 'more right'))
    [chunk] = _table_chunks(tmp_path, f'<p>{PROSE}</p>{_table(("outer one", inner), ("outer two", "last cell"))}')

    assert chunk['text'].count('inner left') == 1
    assert 'inner left | inner right' in chunk['text'].splitlines()


def test_table_in_a_contents_section_is_dropped(tmp_path):
    toc = _table(*[(f'Chapter {i}', f'{i * 10}') for i in range(1, 9)])

    assert not _table_chunks(tmp_path, f'<p>{PROSE}</p><h2>Contents</h2>{toc}')


def test_long_table_splits_between_rows(tmp_path):
    rows = [(f'key{i}', f'{i} ' + 'word ' * 7) for i in range(100)]
    chunks = _table_chunks(tmp_path, f'<p>{PROSE}</p>{_table(*rows, caption="Table 3: Keys", head=("Key", "Use"))}')

    assert len(chunks) > 2
    assert all(c['word_count'] <= 400 for c in chunks)
    assert all(c['text'].splitlines()[:2] == ['Table 3: Keys', 'Key | Use'] for c in chunks)
    body = [line for c in chunks for line in c['text'].splitlines()[2:]]
    assert body == [f'{k} | {v.strip()}' for k, v in rows]
    assert len({c['stable_id'] for c in chunks}) == len(chunks)


def test_single_long_row_stays_whole(tmp_path):
    rows = [('small', 'row one'), ('big', 'word ' * 450), ('small', 'row two')]
    chunks = _table_chunks(tmp_path, f'<p>{PROSE}</p>{_table(*rows)}')

    assert [c['text'].splitlines()[0].split(' | ')[0] for c in chunks] == ['small', 'big', 'small']
    assert chunks[1]['text'].split().count('word') == 450


def test_other_chunks_identical_with_tables_on_and_off(tmp_path):
    long_prose = ''.join(f'<p>{PROSE} Number {i}.</p>' for i in range(60))
    partly_kept = _table(('<p>Long enough to be kept</p>', 'x'), ('<p>Also long enough, this</p>', '  <b>y</b>   <i>z</i>'))
    body = (f'<h2>One</h2>{long_prose}{REPLY}{long_prose}<div>{partly_kept}</div>'
            f'<h2>Two</h2><ul><li>An item in a list<div>{REPLY}</div></li></ul>{long_prose}{REPLY}{REPLY}')
    fields = ('paragraph_id', 'text', 'heading_path', 'content_type', 'merged_paragraph_ids', 'quality_flags')

    on = _parser_chunks(tmp_path, body)
    off = _parser_chunks(tmp_path, body, extract_tables=False)
    def key(c): return [c.get(f) for f in fields]

    assert len([c for c in on if c['content_type'] == 'table']) == 5
    assert [key(c) for c in on if c['content_type'] != 'table'] == [key(c) for c in off]


def test_numeric_table_deleted_as_noise_gets_its_own_chunk(tmp_path):
    """The figure is kept as one paragraph, which the noise filter then drops for being mostly numbers."""
    results = _table(('Accuracy', '0.52', '0.88', '0.91'), ('F1', '0.48', '0.87', '0.90'), ('Loss', '1.2', '0.4', '0.3'))

    [chunk] = _table_chunks(tmp_path, f'<p>{PROSE}</p><figure>{results}</figure>')
    assert 'F1 | 0.48 | 0.87 | 0.90' in chunk['text'].splitlines()
