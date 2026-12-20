// Only registered on the container's outbound network, never on a public route.
export async function query(db, request) {
  const [sql, rows] = await request.json();
  const statements = rows.map(args => db.prepare(sql).bind(...args));
  if (/^\s*(SELECT|WITH)\b/i.test(sql)) {
    if (statements.length !== 1) throw new Error("Unexpected read batch");
    const [columns, ...data] = await statements[0].raw({ columnNames: true });
    return Response.json({ columns, rows: data });
  }
  await db.batch(statements);
  return Response.json({ columns: [], rows: [] });
}
