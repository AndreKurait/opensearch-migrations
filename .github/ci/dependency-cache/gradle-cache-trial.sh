#!/usr/bin/env bash
set -euo pipefail
phase=${1:?Missing trial phase}
if [[ $phase == changed ]]; then
  # Only the disposable sandbox checkout is modified. A new test changes the test classpath.
  file=s3Common/src/test/java/org/opensearch/migrations/s3sink/RotatingGzipS3ObjectWriterTest.java
  sed -i '/^class RotatingGzipS3ObjectWriterTest {/a\    @Test void cacheInvalidationProbe() { assertTrue(true); }' "$file"
fi
started=$SECONDS
./gradlew --build-cache --console=plain :awsUtilities:test :s3Common:test | tee /tmp/gradle-trial.log
for project in awsUtilities s3Common; do
  outcome="> Task :$project:test"
  if [[ $phase == warm || ($phase == changed && $project == awsUtilities) ]]; then outcome+=' FROM-CACHE'; fi
  grep -Fx "$outcome" /tmp/gradle-trial.log
  grep -q '<testcase ' "$project"/build/test-results/test/TEST-*.xml
done
if [[ $phase == changed ]]; then grep -q 'cacheInvalidationProbe' s3Common/build/test-results/test/TEST-*.xml; fi
echo "Gradle cache trial $phase completed in $((SECONDS-started)) seconds."
