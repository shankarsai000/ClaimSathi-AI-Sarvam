import http from 'k6/http';
import { check, fail, sleep } from 'k6';

/**
 * ClaimSathi AI — 50-Session End-to-End Load Test (k6) [S2.10][G-17]
 *
 * Simulates 50 concurrent claim sessions running:
 * 1. Authenticated profile check (Ed25519 JWT)
 * 2. Voice intake turn (/api/voice/converse)
 * 3. Claim creation (/api/claims/)
 * 4. Presigned upload intent (/api/v1/evidence/upload-intent) + direct S3 PUT + confirm
 * 5. Async job status poll (/api/v1/evidence/jobs/{job_id})
 * 6. 9-Section dossier generation (/api/claims/{claim_id}/report)
 *
 * Usage:
 *   k6 run -e BASE_URL=http://127.0.0.1:8080 -e AUTH_TOKEN=<jwt> tests/load/claim_flow_k6.js
 */

const BASE_URL = __ENV.BASE_URL || 'http://127.0.0.1:8080';
const AUTH_TOKEN = __ENV.AUTH_TOKEN || '';

// Minimal valid 1x1 JPEG payload for presigned upload PUT
const JPEG_BYTES = new Uint8Array([
  0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0x4a, 0x46, 0x49, 0x46, 0x00, 0x01, 0x01, 0x01,
  0x00, 0x48, 0x00, 0x48, 0x00, 0x00, 0xff, 0xdb, 0x00, 0x43, 0x00, 0x08, 0x06, 0x06,
  0x07, 0x06, 0x05, 0x08, 0x07, 0x07, 0x07, 0x09, 0x09, 0x08, 0x0a, 0x0c, 0x14, 0x0d,
  0x0c, 0x0b, 0x0b, 0x0c, 0x19, 0x12, 0x13, 0x0f, 0x14, 0x1d, 0x1a, 0x1f, 0x1e, 0x1d,
  0x1a, 0x1c, 0x1c, 0x20, 0x24, 0x2e, 0x27, 0x20, 0x22, 0x2c, 0x23, 0x1c, 0x1c, 0x28,
  0x37, 0x29, 0x2c, 0x30, 0x31, 0x34, 0x34, 0x34, 0x1f, 0x27, 0x39, 0x3d, 0x38, 0x32,
  0x3c, 0x2e, 0x33, 0x34, 0x32, 0xff, 0xc0, 0x00, 0x0b, 0x08, 0x00, 0x01, 0x00, 0x01,
  0x01, 0x01, 0x11, 0x00, 0xff, 0xc4, 0x00, 0x1f, 0x00, 0x00, 0x01, 0x05, 0x01, 0x01,
  0x01, 0x01, 0x01, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x02,
  0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0a, 0x0b, 0xff, 0xda, 0x00, 0x08, 0x01,
  0x01, 0x00, 0x00, 0x3f, 0x00, 0xfb, 0xd2, 0x8a, 0x28, 0x03, 0xff, 0xd9,
]);

export const options = {
  vus: 50,
  iterations: 50,
  thresholds: {
    'http_req_duration{api_type:non_model}': ['p(95)<=300'],
    http_req_failed: ['rate<0.005'],
  },
};

export default function () {
  if (!AUTH_TOKEN) {
    fail('Set AUTH_TOKEN env var with a valid Bearer JWT before running k6.');
  }

  const headers = {
    Authorization: `Bearer ${AUTH_TOKEN}`,
    'Content-Type': 'application/json',
  };
  const nonModelParams = { headers, tags: { api_type: 'non_model' } };

  // 1. Auth check
  const meResp = http.get(`${BASE_URL}/api/auth/me`, nonModelParams);
  check(meResp, { 'auth /me 200': (r) => r.status === 200 });
  sleep(1.0);

  // 2. Voice intake turn (model/NLU tagged separately)
  const voiceResp = http.post(
    `${BASE_URL}/api/voice/converse`,
    JSON.stringify({
      message: 'My car had a front bumper dent near Indiranagar yesterday.',
      language: 'en-IN',
      known_fields: {},
    }),
    { headers, tags: { api_type: 'voice_turn' } }
  );
  check(voiceResp, { 'voice converse 200': (r) => r.status === 200 });
  sleep(1.0);

  // 3. Create claim
  const claimResp = http.post(
    `${BASE_URL}/api/claims/`,
    JSON.stringify({
      policy_reference: `POL-K6-${__VU}-${__ITER}`,
      incident_location: 'Bengaluru',
      incident_date: '2026-12-20',
      vehicle_type: 'car',
      damage_description: 'Front bumper scratch during k6 load test',
      transcript: 'My car had a front bumper scratch in Bengaluru.',
    }),
    nonModelParams
  );
  check(claimResp, { 'claim create 201': (r) => r.status === 201 });
  const claimId = claimResp.json('id');
  sleep(1.0);

  // 4. Presigned upload intent + direct S3 PUT + confirm
  const intentResp = http.post(
    `${BASE_URL}/api/v1/evidence/upload-intent`,
    JSON.stringify({
      claim_id: claimId,
      filename: `k6_${__VU}_${__ITER}.jpg`,
      content_type: 'image/jpeg',
      max_bytes: 5242880,
    }),
    nonModelParams
  );
  check(intentResp, { 'upload-intent 200': (r) => r.status === 200 });
  const evidenceId = intentResp.json('evidence_id');
  const uploadUrl = intentResp.json('upload_url') || intentResp.json('url');
  sleep(1.0);

  if (uploadUrl) {
    const putResp = http.put(uploadUrl, JPEG_BYTES.buffer, {
      headers: { 'Content-Type': 'image/jpeg' },
      tags: { api_type: 'object_storage' },
    });
    check(putResp, { 's3 put 200/204': (r) => r.status === 200 || r.status === 204 });
    sleep(1.0);
  }

  const confirmResp = http.post(
    `${BASE_URL}/api/v1/evidence/${evidenceId}/confirm`,
    JSON.stringify({ claimed_vehicle_type: 'four_wheeler' }),
    nonModelParams
  );
  check(confirmResp, { 'confirm 202': (r) => r.status === 202 });
  const jobId = confirmResp.json('job_id');
  sleep(1.0);

  // 5. Status poll
  const jobResp = http.get(`${BASE_URL}/api/v1/evidence/jobs/${jobId}`, nonModelParams);
  check(jobResp, { 'job status 200': (r) => r.status === 200 });
  sleep(1.0);

  // 6. Dossier generation
  const reportResp = http.post(`${BASE_URL}/api/claims/${claimId}/report`, '{}', nonModelParams);
  check(reportResp, { 'dossier report 200': (r) => r.status === 200 });
}
