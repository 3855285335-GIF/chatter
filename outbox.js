// Persist each send separately so two tabs cannot overwrite each other's queue.
const outbox = (() => {
  let opening;
  function database() {
    if (!opening) opening = new Promise((resolve, reject) => {
      const request = indexedDB.open('chatter-outbox', 1);
      request.onupgradeneeded = () => {
        const queue = request.result.createObjectStore('queue', { keyPath: ['uid', 'id'] });
        queue.createIndex('uid', 'uid');
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => { opening = null; reject(request.error); };
    });
    return opening;
  }
  async function run(mode, operation) {
    const db = await database();
    return new Promise((resolve, reject) => {
      const tx = db.transaction('queue', mode);
      const req = operation(tx.objectStore('queue'));
      tx.oncomplete = () => resolve(req.result);
      tx.onabort = () => reject(tx.error);
    });
  }
  return {
    save: (uid, m) => run('readwrite', store => store.put({ uid, id: m.id, message: m })),
    remove: (uid, id) => run('readwrite', store => store.delete([uid, id])),
    list: uid => run('readonly', store => store.index('uid').getAll(uid)),
    async clear(uid) {
      const records = await this.list(uid);
      await Promise.all(records.map(r => this.remove(uid, r.id)));
    }
  };
})();
