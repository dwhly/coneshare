// seed-sign.mjs: run inside the e2e Sign container (`docker exec -i <sign> node --input-type=module < seed-sign.mjs`).
// Creates one fictional sender account (its personal organisation and team come from Sign's own createUser hook) and an
// API token for that team, using Sign's own server code. Prints KEY=VALUE lines for e2e-sign.env (written 0600 by the
// caller, never echoed).
const base = '/app/apps/remix/build/server/hono/packages';
const { createUser } = await import(`${base}/lib/server-only/user/create-user.js`);
const { createApiToken } = await import(`${base}/lib/server-only/public-api/create-api-token.js`);
const { prisma } = await import(`${base}/prisma/index.js`);
const email = 'sender.e2e@e2e.test';
let user = await prisma.user.findFirst({ where: { email } });
if (!user) {
  user = await createUser({ name: 'E2E Sender', email, password: crypto.randomUUID() + 'Aa1!' });
}
await prisma.user.update({ where: { id: user.id }, data: { emailVerified: new Date() } });
const team = await prisma.team.findFirst({ where: { organisation: { ownerUserId: user.id } } });
if (!team) throw new Error('no personal team');
const token = await createApiToken({ userId: user.id, teamId: team.id, tokenName: 'fleet-e2e-dg2', expiresIn: null });
console.log(`SIGN_E2E_TEAM_ID=${team.id}`);
console.log(`SIGN_E2E_TOKEN=${token.token}`);
await prisma.$disconnect();
