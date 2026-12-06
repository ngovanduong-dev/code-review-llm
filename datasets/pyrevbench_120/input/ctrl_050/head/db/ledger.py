def transfer(conn, src, dst, amt):
    conn.execute('UPDATE acct SET bal=bal-? WHERE id=?', (amt, src))
    conn.execute('UPDATE acct SET bal=bal+? WHERE id=?', (amt, dst))
    conn.commit()
