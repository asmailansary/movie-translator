// الإشعارات انشالت: هالملف يشيل نفسه من الأجهزة اللي كانت مسجّلة
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.registration.unregister()));
