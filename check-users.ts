import { getDb } from "./api/queries/connection";
import * as schema from "./db/schema";

const db = getDb();
const users = await db.select().from(schema.users);
console.log("Users in DB:", users.length);
users.forEach((u) => console.log("  -", u.username, "| role:", u.role, "| id:", u.id));
