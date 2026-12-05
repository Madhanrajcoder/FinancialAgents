function isHeader(cells) {
  return cells.length === 2 && cells[0].toLowerCase() === 'when' && cells[1].toLowerCase() === 'instruction'
}

function markdownCells(line) {
  return line.trim().replace(/^\||(?<!\\)\|$/g, '').split(/(?<!\\)\|/)
    .map(cell => cell.replace(/\\\|/g, '|').trim())
}

export function readRuleTable(clipboard) {
  const html = clipboard.getData('text/html')
  const plain = clipboard.getData('text/plain')
  const lines = plain.split(/\r\n?|\n/).filter(line => line.trim())
  let rows
  if (/<table[\s>]/i.test(html)) {
    const document = new DOMParser().parseFromString(html, 'text/html')
    const tables = document.querySelectorAll('table')
    if (tables.length !== 1) throw new Error('Paste one table at a time.')
    rows = Array.from(tables[0].rows, row => Array.from(row.cells, cell => cell.textContent.trim()))
  } else if (plain.includes('\t')) {
    rows = lines.map(line => line.split('\t').map(cell => cell.trim()))
  } else if (lines.length && (/^\s*\|.*\|/.test(lines[0]) || isHeader(markdownCells(lines[0])))) {
    rows = lines.map(markdownCells)
    if (isHeader(rows[0]) && rows[1]?.length === 2 && rows[1].every(cell => /^:?-{3,}:?$/.test(cell))) {
      rows.splice(1, 1)
    }
  } else {
    return null
  }

  if (rows[0] && isHeader(rows[0])) rows.shift()
  if (!rows.length) throw new Error('Include at least one rule below the column headings.')
  return rows.map(cells => {
    if (cells.length !== 2) throw new Error('Use two columns in every row, When and Instruction.')
    const [rule_pattern, rule_action] = cells
    return { rule_pattern, rule_action }
  })
}
